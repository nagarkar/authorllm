-- Shared semantic adapter from AuthorLM's file wrappers to Pandoc writers.
-- Typography stays in pdf-header.tex and epub.css; this filter only assigns
-- roles and carries file boundaries to the writer that can express them.

local seen_file = false
local matter_stage = 0

local function has_class(element, wanted)
  for _, class in ipairs(element.classes) do
    if class == wanted then
      return true
    end
  end
  return false
end

function Div(div)
  if not has_class(div, "authorlm-file") then
    return nil
  end

  -- A continuation file (export setting continuation_level) runs on
  -- from the essay before it: no page break.
  if seen_file and not has_class(div, "authorlm-continuation") then
    table.insert(div.content, 1,
      pandoc.RawBlock("latex", "\\AuthorLMEssayBreak{}"))
  end
  seen_file = true

  -- Matter is monotonic — front, then main, then back — and the hook
  -- fires when the book first ADVANCES to a matter. A front-matter file
  -- filed after the main matter has begun (SMSTTD's preface sits under
  -- chapter 1) must not fire \frontmatter again: that would send the
  -- folios back to roman for the rest of the book.
  local order = {front = 1, main = 2, back = 3}
  local hooks = {"\\AuthorLMFrontMatter{}", "\\AuthorLMMainMatter{}",
                 "\\AuthorLMBackMatter{}"}
  for matter, rank in pairs(order) do
    if has_class(div, "authorlm-matter-" .. matter) and rank > matter_stage then
      matter_stage = rank
      table.insert(div.content, 1, pandoc.RawBlock("latex", hooks[rank]))
    end
  end

  if has_class(div, "authorlm-title-page") then
    table.insert(div.content, 1,
      pandoc.RawBlock("latex", "\\thispagestyle{empty}"))
    for index, block in ipairs(div.content) do
      if block.t == "Header" and block.level == 1 then
        table.insert(block.classes, "authorlm-book-title")
        table.insert(block.content, 1,
          pandoc.RawInline("latex", "\\AuthorLMBookTitle{}"))
        div.content[index] = block
        break
      end
    end
  end

  return div
end

-- EPUB: Pandoc's writer starts a chapter file, and a contents entry, at
-- each top-level heading it can see, and it sees none inside a wrapper.
-- So a file with a level-1 heading is unwrapped and its heading starts
-- the chapter. What stood above that heading (an epigraph) is set under
-- it, in a block of its own, so it stays in its own chapter. A
-- continuation file is unwrapped too and runs on in the chapter before
-- it. A file with no level-1 heading keeps its wrapper, which epub.css
-- starts on a new page inside the chapter it follows.
local function chapter_heading(blocks)
  for index, block in ipairs(blocks) do
    if block.t == "Header" and block.level == 1 then
      return index
    end
  end
  return nil
end

local front_kinds = {
  preface = "preface", foreword = "foreword", dedication = "dedication",
  acknowledgments = "acknowledgments", acknowledgements = "acknowledgments",
  copyright = "copyright-page", epigraph = "epigraph",
}

local function extend(list, blocks, from, to)
  for index = from, to do
    if blocks[index].t ~= "RawBlock" then
      table.insert(list, blocks[index])
    end
  end
end

function Pandoc(doc)
  if not FORMAT:match("epub") then
    return nil
  end
  local out = {}
  for _, block in ipairs(doc.blocks) do
    local is_file = block.t == "Div" and has_class(block, "authorlm-file")
    local at = is_file and chapter_heading(block.content) or nil
    if at then
      local inner = block.content
      local lead, rest = {}, {}
      extend(lead, inner, 1, at - 1)
      extend(rest, inner, at + 1, #inner)
      local heading = inner[at]
      local said_heading = pandoc.utils.stringify(heading)
      if has_class(block, "authorlm-title-page") then
        -- The title page is where the book opens, not a chapter to turn to.
        table.insert(heading.classes, "unlisted")
        heading.attributes["epub:type"] = "titlepage"
      elseif has_class(block, "authorlm-matter-front") then
        -- Front matter a reader's app knows by name is marked as such, so
        -- the app can open the book at the first page of its body.
        local kind = front_kinds[said_heading:lower()]
        if kind then
          heading.attributes["epub:type"] = kind
        end
      end
      -- toc.toml `heading`: a page named by a heading that is not set as
      -- a title (structure.HEADING_KEY). The class rides on the heading;
      -- epub.css leaves it off the page or sets it as a paragraph.
      for _, style in ipairs({"hidden", "plain"}) do
        if has_class(block, "authorlm-heading-" .. style) then
          table.insert(heading.classes, "authorlm-heading-" .. style)
        end
      end
      -- A dedication and an epigraph each stand alone on a page.
      local alone = {dedication = "authorlm-dedication",
                     epigraph = "authorlm-epigraph-page"}
      local kind_class = alone[heading.attributes["epub:type"] or ""]
      if kind_class then
        table.insert(heading.classes, kind_class)
      end
      if heading.attributes["epub:type"] == "epigraph" then
        -- An epigraph is met on the way in; a contents list does not name it.
        table.insert(heading.classes, "unlisted")
      end
      if said_heading:match("%.%s*$") then
        -- A heading that is a sentence (a closing line) is not a title
        -- to list in the contents.
        table.insert(heading.classes, "unlisted")
      end
      table.insert(out, heading)
      if #lead > 0 then
        table.insert(out, pandoc.Div(lead, pandoc.Attr("", {"authorlm-epigraph"})))
      end
      if has_class(block, "authorlm-title-page") then
        -- The generated title page is off when the book has its own
        -- (export.py), so the author and the copyright line it carried
        -- are set here, unless the book already names them.
        -- The page names its author itself or is given the name. A book
        -- with a copyright page says its rights there, once.
        local said = {author = pandoc.utils.stringify(pandoc.Div(inner)),
                      rights = pandoc.utils.stringify(pandoc.Div(doc.blocks))}
        for _, key in ipairs({"author", "rights"}) do
          local value = doc.meta[key] and pandoc.utils.stringify(doc.meta[key]) or ""
          if value ~= "" and not said[key]:find(value, 1, true) then
            table.insert(rest, pandoc.Div({pandoc.Para({pandoc.Str(value)})},
              pandoc.Attr("", {"authorlm-" .. key})))
          end
        end
        if #rest > 0 then
          table.insert(out, pandoc.Div(rest, pandoc.Attr("", {"authorlm-title-page"})))
        end
      else
        extend(out, rest, 1, #rest)
      end
    elseif is_file and has_class(block, "authorlm-continuation") and #out > 0 then
      extend(out, block.content, 1, #block.content)
    else
      table.insert(out, block)
    end
  end
  doc.blocks = out
  return doc
end
