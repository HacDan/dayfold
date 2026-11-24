--[[ Checks the reader integration: KOReader keeps its own end-of-book action, and Dayfold only
takes over while a Dayfold edition is the open document.

KOReader is not available here, so every module the plugin requires is stubbed — enough to load
the plugin's files, nothing more. The plugin's own modules still load from disk.

    luajit koreader/tests/test_reader_hook.lua
--]]

local source = debug.getinfo(1, "S").source:sub(2)
local here = source:match("^(.*)[/\\][^/\\]+$") or "."
local plugin = here .. "/../plugins/dayfold.koplugin"
package.path = plugin .. "/?.lua;" .. package.path

local function stub()
    local m = {}
    function m.extend(self, t)
        t = t or {}
        t.__index = t
        return setmetatable(t, { __index = self })
    end
    -- Permissive: any member is a no-op function, and the module itself is callable like
    -- KOReader's gettext (which returns the source string when it has no translation).
    return setmetatable(m, {
        __index = function() return function() return nil end end,
        __call = function(_, msgid) return msgid end,
    })
end

local gettext = setmetatable({ current_lang = "en" }, { __call = function(_, m) return m end })

-- The plugin folder, as lfs reports it: the library's catalogue reads it through localEditions.
local folder = "/mnt/us/documents/Dayfold"
local listing = {}
local lfs = {
    attributes = function(path) if path == folder then return "directory" end end,
    dir = function()
        local i = 0
        return function() i = i + 1; return listing[i] end
    end,
}

table.insert(package.loaders, 1, function(name)
    if name:match("^dayfold") then return nil end  -- the plugin's own files come from disk
    if name == "gettext" then return function() return gettext end end
    if name == "libs/libkoreader-lfs" then return function() return lfs end end
    return function() return stub() end
end)

G_reader_settings = { readSetting = function() return nil end }

local Dayfold = dofile(plugin .. "/main.lua")

-- A plugin instance, as KOReader builds it: the class provides isEdition/onEditionEnd.
local reader = setmetatable({ config = {}, settings = {}, ui = {} }, { __index = Dayfold })
local original = 0
reader.ui.status = { onEndOfBook = function() original = original + 1; return "ko-reader" end }
reader.ui.document = { file = "/mnt/us/documents/Dayfold/dayfold-2026-11-15-0001.epub" }
Dayfold.hookReader(reader)

assert(reader.ui.status.onEndOfBook(reader.ui.status) == true, "edition: Dayfold takes over")
assert(original == 0, "edition: KOReader's handler must not run")

reader.ui.document.file = "/mnt/us/documents/novel.epub"
assert(reader.ui.status.onEndOfBook(reader.ui.status) == "ko-reader", "other book: KOReader's handler")
assert(original == 1, "other book: handler ran once")

-- Hooking again must not stack wrappers or lose the original.
Dayfold.hookReader(reader)
reader.ui.document.file = "/mnt/us/documents/Dayfold/dayfold-2026-11-16-0001.epub"
assert(reader.ui.status.onEndOfBook(reader.ui.status) == true, "second edition: Dayfold takes over")
reader.ui.document.file = "/mnt/us/documents/other.epub"
assert(reader.ui.status.onEndOfBook(reader.ui.status) == "ko-reader" and original == 2,
    "single wrapper, original intact")

-- Each paper's file name ends in the reader's name; the plugin must still take it for an
-- edition, and the library must list it — an unfetched name looks like a lost paper.
assert(Dayfold:isEdition(folder .. "/dayfold-2026-11-15-0001-Ana.epub"),
    "reader-marked paper: an edition")
assert(not Dayfold:isEdition(folder .. "/dayfold-2026-11-15-0001-Ana.games.json"),
    "its puzzles: not an edition")
assert(not Dayfold:isEdition("/mnt/us/documents/novel.epub"), "other book: not an edition")

listing = { "dayfold-2026-11-15-0001-Ana.epub", "dayfold-2026-11-15-0001-Ana.games.json",
            "dayfold-2026-11-14-0001-Ana.epub", "novel.epub" }
local catalogue = setmetatable({ config = { folder = folder } }, { __index = Dayfold })
local editions = catalogue:localEditions()
assert(#editions == 2, "library: the two reader-marked papers, nothing else")
assert(editions[1]:match("2026%-11%-15%-0001%-Ana%.epub$") and
    editions[2]:match("2026%-11%-14%-0001%-Ana%.epub$"), "library: newest first")

print("dayfold plugin reader hook: ok")
