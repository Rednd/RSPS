-- RSPS Studio plugin: on servers hosted by the RSPS launcher, injects the companion
-- chat/name scripts and applies the players' RSPS display names.
--
-- In any other Studio session (editing, your own play tests) the RSPS host doesn't
-- answer on localhost:{{PORT}}, and the plugin does nothing.

local RunService = game:GetService("RunService")
if not (RunService:IsRunning() and RunService:IsServer()) then
	return
end

local HttpService = game:GetService("HttpService")
local Players = game:GetService("Players")
local ServerScriptService = game:GetService("ServerScriptService")
local StarterPlayer = game:GetService("StarterPlayer")
local ReplicatedStorage = game:GetService("ReplicatedStorage")

-- "localhost", not 127.0.0.1: since Studio 0.751, HttpService refuses requests to
-- private/reserved IP addresses ("Request to private/reserved IP addresses is not
-- allowed"), but still allows the name localhost.
local BASE = "http://localhost:{{PORT}}/rsps"

local function request(method: string, path: string, body: any?)
	local ok, res = pcall(function()
		return HttpService:RequestAsync({
			Url = BASE .. path,
			Method = method,
			Headers = { ["Content-Type"] = "application/json" },
			Body = body and HttpService:JSONEncode(body) or nil,
		})
	end)
	if not ok or not res.Success then
		return nil
	end
	local ok2, data = pcall(function()
		return HttpService:JSONDecode(res.Body)
	end)
	return ok2 and data or nil
end

-- The first request in a fresh server occasionally fails, so retry briefly.
local hello = nil
for _ = 1, 5 do
	hello = request("GET", "/hello")
	if hello ~= nil then
		break
	end
	task.wait(1)
end
if type(hello) ~= "table" or hello.rsps ~= 1 then
	return -- not an RSPS-hosted server
end

-- If Studio exposes our server port, make sure this is the server RSPS launched.
local network = game:FindFirstChildOfClass("NetworkServer")
local okPort, port = pcall(function()
	return (network :: any).Port
end)
if okPort and type(port) == "number" and port > 0 and hello.studio_port and port ~= hello.studio_port then
	return
end

local function inject(className: string, name: string, source: string, parent: Instance)
	if parent:FindFirstChild(name) then
		return
	end
	local s = Instance.new(className) :: any
	s.Name = name
	s.Source = source
	s.Parent = parent
end

if hello.companion then
	-- /nick asks the host whether a name is reserved on the master (admins may use any)
	local nameCheck = Instance.new("BindableFunction")
	nameCheck.Name = "RSPSNameAllowed"
	nameCheck.OnInvoke = function(p: Player, name: string): boolean
		local token = p:GetAttribute("RSPSToken")
		local data = request("GET", "/name_ok?token=" .. HttpService:UrlEncode(tostring(token or ""))
			.. "&name=" .. HttpService:UrlEncode(name))
		return not (type(data) == "table" and data.ok == false)
	end
	nameCheck.Parent = game:GetService("ServerStorage")
	inject("Script", "RSPSCompanionServer", script.ServerSource.Value, ServerScriptService)
	inject("LocalScript", "RSPSCompanionClient", script.ClientSource.Value,
		StarterPlayer:WaitForChild("StarterPlayerScripts"))
	-- mirror chat into the RSPS host's log
	task.spawn(function()
		local folder = ReplicatedStorage:WaitForChild("RSPSCompanion", 30)
		local say = folder and folder:WaitForChild("Say", 30) :: RemoteEvent?
		if say then
			say.OnServerEvent:Connect(function(p, text)
				if type(text) == "string" then
					request("POST", "/log", { player = p.Name, name = p:GetAttribute("RSPSName") or p.DisplayName,
						text = text:sub(1, 200) })
				end
			end)
		end
	end)
end

-- Optional: mirror the Output of the server and every client into the RSPS host log.
if hello.debug then
	local LogService = game:GetService("LogService")
	local function forward(source: string, text: string, kind: string)
		request("POST", "/log", { output = source, kind = kind, text = text:sub(1, 500) })
	end
	LogService.MessageOut:Connect(function(text, kind)
		task.spawn(forward, "server", text, kind.Name)
	end)
	local relay = Instance.new("RemoteEvent")
	relay.Name = "RSPSOutput"
	relay.Parent = ReplicatedStorage
	relay.OnServerEvent:Connect(function(p, text, kind)
		if type(text) == "string" then
			forward(p.Name, text, tostring(kind))
		end
	end)
	inject("LocalScript", "RSPSOutputRelay", [==[
local LogService = game:GetService("LogService")
local relay = game:GetService("ReplicatedStorage"):WaitForChild("RSPSOutput")
for _, m in LogService:GetLogHistory() do
	relay:FireServer(m.message, m.messageType.Name)
end
LogService.MessageOut:Connect(function(text, kind)
	relay:FireServer(text, kind.Name)
end)
]==], StarterPlayer:WaitForChild("StarterPlayerScripts"))
end

-- set up by the player data section below, when the host keeps player data
local onClaimed: ((Player, { [string]: any }?) -> ())? = nil

local function claimName(p: Player)
	local data = request("GET", "/claim?player=" .. HttpService:UrlEncode(p.Name))
	if onClaimed then
		onClaimed(p, if type(data) == "table" then data else nil)
	end
	if type(data) ~= "table" then
		return
	end
	if type(data.token) == "string" then
		p:SetAttribute("RSPSToken", data.token)
	end
	if type(data.name) == "string" and data.name ~= "" then
		p:SetAttribute("RSPSName", data.name)
	end
end

-- Player data: the place's DataStoreService uses were pointed at RSPSDataStore (a stand-in,
-- see datastore.luau) when the host loaded it. Its requests come here, and go on to the host.
-- Studio gives test players per-seat UserIds (-1, -2, ...) and names (Player1, ...), so in
-- keys those are swapped for the number each player's saves are filed under, which comes
-- from their launcher and stays the same every visit.
if hello.saves == true then
	local ServerStorage = game:GetService("ServerStorage")
	local saveIds: { [number]: string } = {} -- UserId -> save number
	local nameIds: { [string]: string } = {} -- Player.Name -> save number

	local function useId(p: Player, id: string)
		saveIds[p.UserId] = id
		nameIds[p.Name] = id
	end

	onClaimed = function(p: Player, data: { [string]: any }?)
		if data and type(data.save) == "string" then
			useId(p, data.save)
			return
		end
		task.spawn(function()
			-- their launcher may not have said who they are yet: ask for a few seconds
			local token = data and data.token
			for _ = 1, 32 do
				if type(token) ~= "string" then
					break
				end
				task.wait(0.25)
				local r = request("GET", "/player_id?token=" .. HttpService:UrlEncode(token))
				if type(r) == "table" and type(r.save) == "string" then
					useId(p, r.save)
					return
				end
			end
			-- no lasting id (an older launcher): saves for this visit only
			local guest = data and data.guest
			useId(p, if type(guest) == "string" then guest else string.format("%d", 9e15 + math.random(0, 1e9)))
		end)
	end

	-- a key that names a player in the server waits (briefly) until we know their save number
	local function waitForIds(key: string)
		local deadline = os.clock() + 15
		while os.clock() < deadline do
			local missing = false
			for num in key:gmatch("%-%d+") do
				local uid = tonumber(num)
				if uid and not saveIds[uid] and Players:GetPlayerByUserId(uid) then
					missing = true
				end
			end
			for name in key:gmatch("%f[%w]Player%d+%f[%W]") do
				if not nameIds[name] and Players:FindFirstChild(name) then
					missing = true
				end
			end
			if not missing then
				return
			end
			task.wait(0.1)
		end
	end

	local function toSaveKey(key: string): string
		waitForIds(key)
		key = key:gsub("%-%d+", function(num)
			return saveIds[tonumber(num) :: number]
		end)
		key = key:gsub("%f[%w]Player%d+%f[%W]", function(name)
			return nameIds[name]
		end)
		return key
	end

	-- keys coming back (leaderboards, key lists): players in the server get their UserId back
	local function fromSaveKey(key: string): string
		for _, p in Players:GetPlayers() do
			local id = saveIds[p.UserId]
			if id then
				key = key:gsub(id, tostring(p.UserId))
			end
		end
		return key
	end

	local bridge = Instance.new("BindableFunction")
	bridge.Name = "RSPSDataStoreBridge"
	bridge.OnInvoke = function(req: any)
		if type(req) ~= "table" then
			return { error = "bad request" }
		end
		if type(req.key) == "string" then
			req.key = toSaveKey(req.key)
		end
		if type(req.prefix) == "string" and req.prefix ~= "" then
			req.prefix = toSaveKey(req.prefix)
		end
		local okJson = pcall(function()
			return HttpService:JSONEncode(req)
		end)
		if not okJson then
			return { error = "that value can't be saved (only tables, strings, numbers and booleans can)" }
		end
		local data = nil
		for attempt = 1, 3 do
			data = request("POST", "/datastore", req)
			if data ~= nil then
				break
			end
			task.wait(0.5 * attempt)
		end
		if type(data) ~= "table" then
			return { error = "the host didn't answer" }
		end
		if type(data.items) == "table" then
			for _, item in data.items do
				item.key = fromSaveKey(tostring(item.key))
			end
		end
		if type(data.keys) == "table" then
			for i, k in data.keys do
				data.keys[i] = fromSaveKey(tostring(k))
			end
		end
		return data
	end
	bridge.Parent = ServerStorage
	inject("ModuleScript", "RSPSDataStore", script.DataStoreSource.Value, ServerStorage)
end

local shuttingDown = false

-- A client that leaves with the launcher's Leave button is killed, so it never
-- tells this server it left, and its character would linger until the connection
-- times out. The host reports ended tunnel sessions; remove those players now.
task.spawn(function()
	while true do
		task.wait(1)
		local data = request("GET", "/departed")
		if type(data) == "table" and data.shutdown == true and not shuttingDown then
			-- the host is stopping: remove everyone the normal way, so the game's own
			-- "player left" code saves their progress before the server closes
			shuttingDown = true
			local players = Players:GetPlayers()
			for _, p in players do
				p:Kick("The host stopped the server.")
			end
			request("POST", "/log", { event = "shutdown", players = #players })
		end
		if type(data) == "table" and type(data.tokens) == "table" and #data.tokens > 0 then
			local gone = {}
			for _, t in data.tokens do
				gone[t] = true
			end
			for _, p in Players:GetPlayers() do
				local t = p:GetAttribute("RSPSToken")
				if t and gone[t] then
					p:Kick("Left the server")
				end
			end
		end
	end
end)

-- Voice chat: an on-screen mic button for each player, and where each RSPS player's
-- character is, so the host can make voice quieter with distance.
if hello.voice == true then
	if not ReplicatedStorage:FindFirstChild("RSPSVoiceMute") then
		local toggle = Instance.new("RemoteEvent")
		toggle.Name = "RSPSVoiceMute"
		-- the host's voice range (studs): players further away can't be heard, so the
		-- client hides their talking icons
		if type(hello.voice_range) == "number" and hello.voice_range > 0 then
			toggle:SetAttribute("Range", hello.voice_range)
		end
		toggle.Parent = ReplicatedStorage
		local lastToggle: { [Player]: number } = {}
		toggle.OnServerEvent:Connect(function(p)
			local now = os.clock()
			if lastToggle[p] and now - lastToggle[p] < 0.25 then
				return
			end
			lastToggle[p] = now
			local token = p:GetAttribute("RSPSToken")
			if type(token) ~= "string" then
				return
			end
			local data = request("POST", "/mute", { token = token })
			if type(data) == "table" and type(data.muted) == "boolean" then
				p:SetAttribute("RSPSVoice", data.muted and "muted" or "live")
			end
		end)
		Players.PlayerRemoving:Connect(function(p)
			lastToggle[p] = nil
		end)
	end
	-- clicking another player's head icon mutes them just for you (the host stops sending
	-- you their voice), or unmutes them. Who you've muted is kept on you as RSPSVoiceBlocked:
	-- their UserIds, like ",-2,-3,", so your icons can show it.
	if not ReplicatedStorage:FindFirstChild("RSPSVoiceBlock") then
		local block = Instance.new("RemoteEvent")
		block.Name = "RSPSVoiceBlock"
		block.Parent = ReplicatedStorage
		local lastBlock: { [Player]: number } = {}
		local function setBlocked(p: Player, target: Player, on: boolean)
			local list = p:GetAttribute("RSPSVoiceBlocked")
			list = if type(list) == "string" then list else ","
			local id = "," .. target.UserId .. ","
			list = list:gsub(id:gsub("%-", "%%-"), ",")
			if on then
				list ..= target.UserId .. ","
			end
			p:SetAttribute("RSPSVoiceBlocked", if list == "," then nil else list)
		end
		block.OnServerEvent:Connect(function(p, target, on)
			local now = os.clock()
			if lastBlock[p] and now - lastBlock[p] < 0.25 then
				return
			end
			lastBlock[p] = now
			if typeof(target) ~= "Instance" or not target:IsA("Player") or target == p or target.Parent ~= Players
				or type(on) ~= "boolean" then
				return
			end
			local token, other = p:GetAttribute("RSPSToken"), target:GetAttribute("RSPSToken")
			if type(token) ~= "string" or type(other) ~= "string" then
				return
			end
			local data = request("POST", "/voice_block", { token = token, target = other, blocked = on })
			if type(data) == "table" and type(data.blocked) == "boolean" and p.Parent == Players then
				setBlocked(p, target, data.blocked)
			end
		end)
		Players.PlayerRemoving:Connect(function(gone)
			lastBlock[gone] = nil
			-- whoever joins next in that seat gets the same UserId, but isn't muted
			for _, p in Players:GetPlayers() do
				setBlocked(p, gone, false)
			end
		end)
	end
	-- the voice panel's mic sensitivity (1-10), voice volume and mic volume (percent): passed
	-- to the player's launcher, which applies and remembers them
	if not ReplicatedStorage:FindFirstChild("RSPSVoiceSettings") then
		local change = Instance.new("RemoteEvent")
		change.Name = "RSPSVoiceSettings"
		change.Parent = ReplicatedStorage
		local lastChange: { [Player]: number } = {}
		change.OnServerEvent:Connect(function(p, kind, value)
			local now = os.clock()
			if lastChange[p] and now - lastChange[p] < 0.08 then
				return
			end
			lastChange[p] = now
			local token = p:GetAttribute("RSPSToken")
			if type(token) ~= "string" or (kind ~= "sens" and kind ~= "vol" and kind ~= "gain") or type(value) ~= "number"
				or value ~= value then
				return
			end
			local data = request("POST", "/voice_settings", { token = token, [kind] = math.floor(value + 0.5) })
			if type(data) == "table" and type(data.settings) == "table" then
				p:SetAttribute("RSPSSens", data.settings[1])
				p:SetAttribute("RSPSVol", data.settings[2])
				p:SetAttribute("RSPSGain", data.settings[3])
			end
		end)
		Players.PlayerRemoving:Connect(function(p)
			lastChange[p] = nil
		end)
	end
	inject("LocalScript", "RSPSVoiceButton", script.VoiceButtonSource.Value,
		StarterPlayer:WaitForChild("StarterPlayerScripts"))
	task.spawn(function()
		while true do
			task.wait(0.25)
			local positions = {}
			local present = {} -- everyone in the game: voice reaches only them
			local any = false
			for _, p in Players:GetPlayers() do
				local token = p:GetAttribute("RSPSToken")
				if type(token) == "string" then
					table.insert(present, token)
				end
				local character = p.Character
				local root = character and character:FindFirstChild("HumanoidRootPart")
				if token and root and root:IsA("BasePart") then
					local pos = root.Position
					positions[token] = { math.floor(pos.X * 10) / 10, math.floor(pos.Y * 10) / 10,
						math.floor(pos.Z * 10) / 10 }
					any = true
				end
			end
			local data = request("POST", "/positions", { p = if any then positions else {}, present = present })
			-- each voice player's mic state ("live"/"muted") and how loud they're being heard
			-- (RSPSMic, 0-100), for their on-screen mic button
			if type(data) == "table" and type(data.voice) == "table" then
				local levels = type(data.mic) == "table" and data.mic or {}
				for _, p in Players:GetPlayers() do
					local t = p:GetAttribute("RSPSToken")
					local muted = t and data.voice[t]
					local state = if muted == true then "muted" elseif muted == false then "live" else nil
					if p:GetAttribute("RSPSVoice") ~= state then
						p:SetAttribute("RSPSVoice", state)
					end
					local level = if state == "live" and type(levels[t]) == "number" then levels[t] else nil
					if p:GetAttribute("RSPSMic") ~= level then
						p:SetAttribute("RSPSMic", level)
					end
					-- this player's voice panel settings, when their launcher reports them
					local set = type(data.settings) == "table" and t and data.settings[t]
					local sens = type(set) == "table" and set[1] or nil
					local vol = type(set) == "table" and set[2] or nil
					local gain = type(set) == "table" and set[3] or nil
					if p:GetAttribute("RSPSSens") ~= sens then
						p:SetAttribute("RSPSSens", sens)
					end
					if p:GetAttribute("RSPSVol") ~= vol then
						p:SetAttribute("RSPSVol", vol)
					end
					if p:GetAttribute("RSPSGain") ~= gain then
						p:SetAttribute("RSPSGain", gain)
					end
				end
			end
		end
	end)
end

-- Custom name colors from the master's admins ("#RRGGBB" or "rainbow"), matched like the
-- master matches names: case, spaces and symbols ignored. The companion's client script
-- shows them in chat and the player list.
local colors: { [string]: string } = {}
local function nameKey(name: string): string
	return (string.lower(name):gsub("[^%w\128-\255]", ""))
end
local function applyColor(p: Player)
	local name = p:GetAttribute("RSPSName")
	local color = colors[nameKey(type(name) == "string" and name ~= "" and name or p.Name)]
	if p:GetAttribute("RSPSColor") ~= color then
		p:SetAttribute("RSPSColor", color)
	end
end
task.spawn(function()
	while true do
		local data = request("GET", "/colors")
		if type(data) == "table" and type(data.colors) == "table" then
			local fresh = {}
			for _, c in data.colors do
				if type(c) == "table" and type(c[1]) == "string" and type(c[2]) == "string" then
					fresh[c[1]] = c[2]
				end
			end
			colors = fresh
			for _, p in Players:GetPlayers() do
				applyColor(p)
			end
		end
		task.wait(3)
	end
end)
Players.PlayerAdded:Connect(function(p)
	p:GetAttributeChangedSignal("RSPSName"):Connect(function()
		applyColor(p)
	end)
end)

Players.PlayerAdded:Connect(claimName)
for _, p in Players:GetPlayers() do
	task.spawn(claimName, p)
end
request("POST", "/log", { event = "plugin_ready", companion = hello.companion == true })
