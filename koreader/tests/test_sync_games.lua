--[[ Checks Dayfold:sync: an unchanged edition only asks the tiny JSON feed, the paper and its
puzzles land atomically, a dropped download resumes with an HTTP Range request, and a failed
puzzle download never leaves a stale or truncated games.json next to the edition.

KOReader is not available here; the modules the plugin requires are stubbed, but files, the
download sink and the HTTP client behave for real (including 206 Partial Content) against a
temporary folder.

    luajit koreader/tests/test_sync_games.lua
--]]--

local source = debug.getinfo(1, "S").source:sub(2)
local here = source:match("^(.*)[/\\][^/\\]+$") or "."
local plugin = here .. "/../plugins/dayfold.koplugin"
package.path = plugin .. "/?.lua;" .. package.path

local REAL = {}

-- KOReader's gettext, reduced to what the plugin uses: a callable module with the current UI
-- language, so l10n/pt.po is read for a Portuguese device and msgids pass through otherwise.
REAL["gettext"] = setmetatable({ current_lang = "en" }, { __call = function(_, m) return m end })

local function stub()
    local m = {}
    function m.extend(self, t)
        t = t or {}
        t.__index = t
        return setmetatable(t, { __index = self })
    end
    return setmetatable(m, { __index = function() return function() return nil end end,
                             __call = function(_, s) return s end })
end

local dir = os.tmpname()
os.remove(dir)
os.execute("mkdir -p '" .. dir .. "'")
local function at(name) return dir .. "/" .. name end

local function read(path)
    local f = io.open(path, "rb")
    if not f then return nil end
    local data = f:read("*a")
    f:close()
    return data
end

local function write(path, data)
    local f = assert(io.open(path, "wb"))
    f:write(data)
    f:close()
end

REAL["libs/libkoreader-lfs"] = {
    attributes = function(path, attr)
        if attr == "mode" then return read(path) and "file" or nil end
        return read(path) and #read(path) or nil
    end,
    mkdir = function(path) os.execute("mkdir -p '" .. path .. "'") return true end,
    dir = function() return function() return nil end end,
}
REAL["datastorage"] = {
    getDataDir = function() return at("data") end,
    getSettingsDir = function() return dir end,
}
REAL["util"] = { makePath = function(path) os.execute("mkdir -p '" .. path .. "'") return true end }
REAL["ltn12"] = { sink = {
    file = function(f) return function(chunk)
        if chunk then return f:write(chunk) and 1 or nil end
        f:close()
        return 1
    end end,
    table = function(t) return function(chunk) if chunk then t[#t + 1] = chunk end return 1 end end,
} }
REAL["socket"] = { skip = function(_, a, b, c) return a, b, c end }
REAL["socketutil"] = {
    set_timeout = function() end, reset_timeout = function() end,
    FILE_BLOCK_TIMEOUT = 1, FILE_TOTAL_TIMEOUT = 1, LARGE_BLOCK_TIMEOUT = 1, LARGE_TOTAL_TIMEOUT = 1,
}

-- A tiny in-memory HTTP server: records every request, can fail a URL, drop mid-body or ignore
-- a Range header (some proxies do) and return the whole file with 200.
local state = { meta = nil, bodies = {}, fail = nil, requests = {}, drop_at = nil, ignore_range = false, error = nil }
REAL["json"] = { decode = function() return state.meta end }
REAL["socket.http"] = { request = function(req)
    local range = req.headers and req.headers["Range"]
    state.requests[#state.requests + 1] = { url = req.url, range = range }
    if state.fail and req.url:find(state.fail, 1, true) then
        return nil, "connection reset"
    end
    if state.error and req.url:find(state.error.match, 1, true) then
        if req.sink then req.sink(state.error.body or ""); req.sink(nil) end
        local code = state.error.code
        return code, {}, "HTTP/1.1 " .. tostring(code) .. " Error"
    end
    local body = state.bodies[req.url]
    if body == nil then return 404, {}, "HTTP/1.1 404 Not Found" end
    local start, wants_range = 0, false
    if range then
        local s = tonumber(range:match("^bytes=(%d+)%-$"))
        if s then
            if s >= #body then return 416, {}, "HTTP/1.1 416 Range Not Satisfiable" end
            start, wants_range = s, true
        end
    end
    if wants_range and state.ignore_range then
        start, wants_range = 0, false
    end
    local piece = body:sub(start + 1)
    if state.drop_at and #piece > state.drop_at then
        local n = state.drop_at
        state.drop_at = nil
        if req.sink and n > 0 then req.sink(piece:sub(1, n)) end
        -- no sink(nil): the connection closed before the body ended
        return nil, "closed"
    end
    if req.sink then
        req.sink(piece)
        req.sink(nil)
    end
    if wants_range then
        return 206, { ["content-range"] = "bytes " .. start .. "-" .. (#body - 1) .. "/" .. #body },
               "HTTP/1.1 206 Partial Content"
    end
    return 200, {}, "HTTP/1.1 200 OK"
end }

table.insert(package.loaders, 1, function(name)
    if name:match("^dayfold") then return nil end
    if REAL[name] then return function() return REAL[name] end end
    return function() return stub() end
end)

G_reader_settings = {
    data = {},
    readSetting = function(self, k) return self.data[k] end,
    saveSetting = function(self, k, v) self.data[k] = v end,
    delSetting = function(self, k) self.data[k] = nil end,
}

local Dayfold = dofile(plugin .. "/main.lua")

local store = {}
local settings = {
    flushes = 0,
    readSetting = function(_, key) return store[key] end,
    saveSetting = function(_, key, value) store[key] = value end,
    delSetting = function(_, key) store[key] = nil end,
}
function settings:flush() self.flushes = self.flushes + 1 end

local reader = setmetatable({
    config = { server = "http://server", token = "token", folder = dir, keep = 7 },
    settings = settings,
    ui = {},
}, { __index = Dayfold })

local function sync(meta, bodies, opts)
    if type(opts) == "string" then opts = { fail = opts } end
    opts = opts or {}
    state.meta, state.bodies, state.fail = meta, bodies, opts.fail
    state.drop_at, state.ignore_range = opts.drop_at, opts.ignore_range == true
    state.error = opts.error
    state.requests = {}
    settings.flushes = 0
    reader:sync(false)  -- non-interactive: no dialogs, no network checks
end

local function requested(url)
    local n = 0
    for _, r in ipairs(state.requests) do if r.url == url then n = n + 1 end end
    return n
end

local BASE = "http://server"
local function bodies(extra)
    local out = { [BASE .. "/feed/latest.json"] = "{}" }
    if extra then for k, v in pairs(extra) do out[BASE .. "/feed/" .. k] = v end end
    return out
end

-- 1. Unchanged edition with its puzzles on disk: only the tiny JSON is requested, once flushed.
local epub = "dayfold-2026-11-15-0001.epub"
write(at(epub), "paper")
write(at("dayfold-2026-11-15-0001.games.json"), "old games")
local meta = { id = "e1", rev = 1700000000, epub_name = epub,
               epub = "/feed/latest.epub", games = "/feed/latest.games.json" }
store.last_edition, store.last_rev = meta.id, meta.rev
store.screensaver_enabled = false
sync(meta, bodies())
assert(#state.requests == 1 and state.requests[1].url == BASE .. "/feed/latest.json",
       "unchanged sync asks only for latest.json")
assert(read(at(epub)) == "paper", "the paper is not fetched again")
assert(read(at("dayfold-2026-11-15-0001.games.json")) == "old games", "the puzzles are not fetched again")
assert(settings.flushes == 1, "unchanged sync flushes the settings once")

-- 1b. Same edition but the puzzles are missing and their download fails: no .part is left behind.
os.remove(at("dayfold-2026-11-15-0001.games.json"))
sync(meta, bodies(), "/feed/latest.games.json")
assert(read(at("dayfold-2026-11-15-0001.games.json")) == nil, "no games.json when the fetch fails")
assert(read(at("dayfold-2026-11-15-0001.games.json.part")) == nil, "no .part left behind")

-- 2. A new edition downloads but its puzzles fail: it must not appear with games at all.
local next_epub = "dayfold-2026-11-16-0001.epub"
sync({ id = "e2", epub_name = next_epub, epub = "/feed/latest.epub", games = "/feed/latest.games.json" },
    bodies({ ["latest.epub"] = "new paper" }), "/feed/latest.games.json")
assert(read(at(next_epub)) == "new paper", "the paper itself downloaded")
assert(read(at("dayfold-2026-11-16-0001.games.json")) == nil, "failed games download leaves no games.json")
assert(read(at("dayfold-2026-11-16-0001.games.json.part")) == nil, "no .part left behind")

-- 3. A good download brings the missing games.json next to an unchanged paper.
store.last_edition, store.last_rev = meta.id, meta.rev
sync(meta, bodies({ ["latest.games.json"] = "new games" }))
assert(read(at("dayfold-2026-11-15-0001.games.json")) == "new games", "good download brings the games")
assert(read(at("dayfold-2026-11-15-0001.games.json.part")) == nil, "no .part left behind")

-- 4. Re-typeset on the server: same id and file name, new revision -> fetch the paper again.
write(at(epub), "paper v1")
write(at("dayfold-2026-11-15-0001.games.json"), "old games")
store.last_edition, store.last_rev = "e1", 1700000000
sync({ id = "e1", rev = 1700000600, epub_name = epub,
       epub = "/feed/latest.epub", games = "/feed/latest.games.json" },
    bodies({ ["latest.epub"] = "re-typeset paper", ["latest.games.json"] = "re-typeset games" }))
assert(read(at(epub)) == "re-typeset paper", "new revision: the paper is fetched again")
assert(read(at("dayfold-2026-11-15-0001.games.json")) == "re-typeset games", "and its puzzles")
assert(store.last_rev == 1700000600, "the new revision is stored")
assert(state.requests[1].range == nil, "a new edition downloads from byte zero")

-- 5. Sleep screen: the cover is downloaded once when enabled and missing, never again unchanged.
local ss_meta = { id = "e4", rev = 1700001000, epub_name = "dayfold-2026-11-18-0001.epub",
                  epub = "/feed/latest.epub", games = "/feed/latest.games.json",
                  cover = "/feed/latest.cover.png", screensaver = true }
write(at(ss_meta.epub_name), "paper ss")
write(at("dayfold-2026-11-18-0001.games.json"), "games ss")
store.last_edition, store.last_rev = ss_meta.id, ss_meta.rev
store.screensaver_enabled, store.cover_id, store.cover_rev = nil, nil, nil
local cover_path = at("data/dayfold-screensaver/cover.png")
sync(ss_meta, bodies({ ["latest.cover.png"] = "cover bytes" }))
assert(read(cover_path) == "cover bytes", "the sleep screen cover is downloaded when enabled")
assert(requested(BASE .. "/feed/latest.cover.png") == 1, "one cover request")
sync(ss_meta, bodies())  -- no cover body: a request would 404, so success means none was made
assert(read(cover_path) == "cover bytes", "the cover stays")
assert(#state.requests == 1 and state.requests[1].url == BASE .. "/feed/latest.json",
       "unchanged sync with screensaver on asks only for latest.json")
assert(settings.flushes == 1, "and still flushes once")

-- 6. Dropped connection at 60%: the .part is kept and the next sync resumes with a Range request.
local FULL = string.rep("0123456789", 100)  -- 1000 bytes
local rmeta = { id = "e5", rev = 1700002000, epub_name = "dayfold-2026-11-20-0001.epub",
                epub = "/feed/latest.epub", games = "/feed/latest.games.json", size = #FULL }
local function rbody(paper)
    return bodies({ ["latest.epub"] = paper or FULL, ["latest.games.json"] = "games" })
end
store.last_edition, store.last_rev = "old", 1
sync(rmeta, rbody(), { drop_at = 600 })
assert(read(at(rmeta.epub_name)) == nil, "an interrupted download never leaves a paper at the final name")
assert(read(at(rmeta.epub_name .. ".part")) == FULL:sub(1, 600), "the partial download is kept")
assert(store.part_id == rmeta.id and store.part_rev == rmeta.rev, "the partial is tied to the edition and revision")
sync(rmeta, rbody())
local epub_reqs = {}
for _, r in ipairs(state.requests) do if r.url == BASE .. "/feed/latest.epub" then epub_reqs[#epub_reqs + 1] = r end end
assert(#epub_reqs == 1 and epub_reqs[1].range == "bytes=600-", "the retry resumes from the partial size")
assert(read(at(rmeta.epub_name)) == FULL, "the resumed download is the complete paper")
assert(read(at(rmeta.epub_name .. ".part")) == nil, "the .part is gone after the rename")
assert(store.part_id == nil and store.part_rev == nil, "the partial state is cleared")
assert(store.last_edition == rmeta.id and store.last_rev == rmeta.rev, "the edition is recorded")

-- 6b. Two drops in a row: every retry continues from the growing .part, never from zero.
local dmeta = { id = "e10", rev = 1700002500, epub_name = "dayfold-2026-11-25-0001.epub",
                epub = "/feed/latest.epub", games = "/feed/latest.games.json", size = #FULL }
store.last_edition, store.last_rev = "old", 1
sync(dmeta, rbody(), { drop_at = 500 })
assert(read(at(dmeta.epub_name .. ".part")) == FULL:sub(1, 500), "first drop keeps 500 bytes")
sync(dmeta, rbody(), { drop_at = 200 })
epub_reqs = {}
for _, r in ipairs(state.requests) do if r.url == BASE .. "/feed/latest.epub" then epub_reqs[#epub_reqs + 1] = r end end
assert(#epub_reqs == 1 and epub_reqs[1].range == "bytes=500-", "second try resumes from 500")
assert(read(at(dmeta.epub_name .. ".part")) == FULL:sub(1, 700), "second drop keeps the extra 200 bytes")
sync(dmeta, rbody())
epub_reqs = {}
for _, r in ipairs(state.requests) do if r.url == BASE .. "/feed/latest.epub" then epub_reqs[#epub_reqs + 1] = r end end
assert(#epub_reqs == 1 and epub_reqs[1].range == "bytes=700-", "third try resumes from 700")
assert(read(at(dmeta.epub_name)) == FULL, "the paper is complete after two resumes")
assert(read(at(dmeta.epub_name .. ".part")) == nil, "no .part after the final rename")

-- 7. A server that ignores Range and answers 200 with the whole body: retry cleanly from zero.
local imeta = { id = "e6", rev = 1700003000, epub_name = "dayfold-2026-11-21-0001.epub",
                epub = "/feed/latest.epub", games = "/feed/latest.games.json", size = #FULL }
store.last_edition, store.last_rev = "old", 1
sync(imeta, rbody(), { drop_at = 400 })
assert(read(at(imeta.epub_name .. ".part")) == FULL:sub(1, 400), "partial kept before the 200 fallback")
sync(imeta, rbody(), { ignore_range = true })
epub_reqs = {}
for _, r in ipairs(state.requests) do if r.url == BASE .. "/feed/latest.epub" then epub_reqs[#epub_reqs + 1] = r end end
assert(#epub_reqs == 2, "a 200 reply to Range triggers one clean retry")
assert(epub_reqs[1].range == "bytes=400-" and epub_reqs[2].range == nil, "the retry asks for the whole paper")
assert(read(at(imeta.epub_name)) == FULL, "the fallback paper is not doubled or corrupted")
assert(read(at(imeta.epub_name .. ".part")) == nil, "no .part left")

-- 8. A newer revision makes an old .part stale: it is discarded and the paper starts from byte zero.
local stmeta = { id = "e7", rev = 1700004000, epub_name = "dayfold-2026-11-22-0001.epub",
                 epub = "/feed/latest.epub", games = "/feed/latest.games.json", size = #FULL }
store.last_edition, store.last_rev = "old", 1
sync(stmeta, rbody(), { drop_at = 500 })
assert(read(at(stmeta.epub_name .. ".part")) == FULL:sub(1, 500), "partial kept")
local NEW = string.rep("abcdefghij", 100)
sync({ id = stmeta.id, rev = 1700005000, epub_name = stmeta.epub_name,
       epub = "/feed/latest.epub", games = "/feed/latest.games.json", size = #NEW }, rbody(NEW))
epub_reqs = {}
for _, r in ipairs(state.requests) do if r.url == BASE .. "/feed/latest.epub" then epub_reqs[#epub_reqs + 1] = r end end
assert(#epub_reqs == 1 and epub_reqs[1].range == nil, "a new revision never resumes the old partial")
assert(read(at(stmeta.epub_name)) == NEW, "the new revision is complete")
assert(store.part_id == nil and store.part_rev == nil, "partial state cleared")

-- 9. A short body (size mismatch) is never renamed over the paper; the bad .part is removed.
local smeta = { id = "e8", rev = 1700006000, epub_name = "dayfold-2026-11-23-0001.epub",
                epub = "/feed/latest.epub", games = "/feed/latest.games.json", size = #FULL + 50 }
store.last_edition, store.last_rev = "old", 1
sync(smeta, rbody())
assert(read(at(smeta.epub_name)) == nil, "an incomplete body is never published")
assert(read(at(smeta.epub_name .. ".part")) == nil, "the bad partial is removed")
assert(store.last_edition ~= smeta.id, "the edition is not marked as synced")
assert(store.part_id == nil, "partial state cleared")

-- 10. An HTTP error discards the partial instead of leaving it to be resumed forever.
local fmeta = { id = "e9", rev = 1700007000, epub_name = "dayfold-2026-11-24-0001.epub",
                epub = "/feed/latest.epub", games = "/feed/latest.games.json", size = #FULL }
store.last_edition, store.last_rev = "old", 1
sync(fmeta, rbody(), { drop_at = 300 })
assert(read(at(fmeta.epub_name .. ".part")) == FULL:sub(1, 300), "partial kept")
sync(fmeta, { [BASE .. "/feed/latest.json"] = "{}", [BASE .. "/feed/latest.epub"] = nil })
assert(read(at(fmeta.epub_name .. ".part")) == nil, "404 removes the partial")
assert(store.part_id == nil and store.part_rev == nil, "404 clears the partial state")

-- 11. An HTTP 500 body written by the server is not appended to the partial or kept as one.
sync(fmeta, rbody(), { drop_at = 300 })
assert(read(at(fmeta.epub_name .. ".part")) == FULL:sub(1, 300), "partial kept before the error")
sync(fmeta, rbody(), { error = { match = "/feed/latest.epub", code = 500, body = "server error body" } })
assert(read(at(fmeta.epub_name .. ".part")) == nil, "500 body is not kept as a partial")
assert(store.part_id == nil and store.part_rev == nil, "500 clears the partial state")

-- 12. A 500 with a body on a fresh download is never published or resumed.
local emeta = { id = "e11", rev = 1700008000, epub_name = "dayfold-2026-11-26-0001.epub",
                epub = "/feed/latest.epub", games = "/feed/latest.games.json", size = #FULL }
store.last_edition, store.last_rev = "old", 1
sync(emeta, rbody(), { error = { match = "/feed/latest.epub", code = 500, body = "server error body" } })
assert(read(at(emeta.epub_name)) == nil, "no paper from an error body")
assert(read(at(emeta.epub_name .. ".part")) == nil, "no partial left after an error body")
assert(store.part_id == nil and store.part_rev == nil, "error body does not start a resume")

os.execute("rm -rf '" .. dir .. "'")
print("dayfold plugin sync games: ok")
