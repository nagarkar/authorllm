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
-- So a file that opens with a level-1 heading is unwrapped: its heading
-- starts the chapter. A continuation file is unwrapped too and runs on
-- in the chapter before it. Any other file (no heading, or an epigraph
-- above its heading) keeps its wrapper, which epub.css starts on a new
-- page inside the chapter it follows; a heading inside it has no
-- contents entry.
local function first_content(blocks)
  for _, block in ipairs(blocks) do
    if block.t ~= "RawBlock" then
      return block
    end
  end
  return nil
end

function Pandoc(doc)
  if not FORMAT:match("epub") then
    return nil
  end
  local out = {}
  for _, block in ipairs(doc.blocks) do
    local is_file = block.t == "Div" and has_class(block, "authorlm-file")
    local first = is_file and first_content(block.content) or nil
    local opens_chapter = first and first.t == "Header" and first.level == 1
    if is_file and has_class(block, "authorlm-title-page") and opens_chapter then
      -- The title heading starts the chapter; the lines under it keep
      -- the title-page class for epub.css.
      local rest = {}
      local placed = false
      for _, inner in ipairs(block.content) do
        if not placed and inner == first then
          table.insert(out, inner)
          placed = true
        elseif inner.t ~= "RawBlock" then
          table.insert(rest, inner)
        end
      end
      -- The generated title page is off when the book has its own
      -- (export.py), so the author and the copyright line it carried
      -- are set here, unless the page already names them.
      local said = pandoc.utils.stringify(pandoc.Div(block.content))
      for _, key in ipairs({"author", "rights"}) do
        local value = doc.meta[key] and pandoc.utils.stringify(doc.meta[key]) or ""
        if value ~= "" and not said:find(value, 1, true) then
          table.insert(rest, pandoc.Div({pandoc.Para({pandoc.Str(value)})},
            pandoc.Attr("", {"authorlm-" .. key})))
        end
      end
      if #rest > 0 then
        table.insert(out, pandoc.Div(rest, pandoc.Attr("", {"authorlm-title-page"})))
      end
    elseif is_file and (opens_chapter
        or (has_class(block, "authorlm-continuation") and #out > 0)) then
      for _, inner in ipairs(block.content) do
        table.insert(out, inner)
      end
    else
      table.insert(out, block)
    end
  end
  doc.blocks = out
  return doc
end
