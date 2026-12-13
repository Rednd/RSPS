-- RSPS Studio plugin: on servers hosted by the RSPS launcher, injects the companion
-- chat/name scripts and applies the players' RSPS display names.
--
-- In any other Studio session (editing, your own play tests) the RSPS host doesn't
-- answer on 127.0.0.1:{{PORT}}, and the plugin does nothing.

local RunService = game:GetService("RunService")
if not (RunService:IsRunning() and RunService:IsServer()) then
	return
end

local HttpService = game:GetService("HttpService")
local Players = game:GetService("Players")
local ServerScriptService = game:GetService("ServerScriptService")
local StarterPlayer = game:GetService("StarterPlayer")
local ReplicatedStorage = game:GetService("ReplicatedStorage")

local BASE = "http://127.0.0.1:{{PORT}}/rsps"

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

local function claimName(p: Player)
	local data = request("GET", "/claim?player=" .. HttpService:UrlEncode(p.Name))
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

-- A client that leaves with the launcher's Leave button is killed, so it never
-- tells this server it left, and its character would linger until the connection
-- times out. The host reports ended tunnel sessions; remove those players now.
task.spawn(function()
	while true do
		task.wait(1)
		local data = request("GET", "/departed")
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
			local any = false
			for _, p in Players:GetPlayers() do
				local token = p:GetAttribute("RSPSToken")
				local character = p.Character
				local root = character and character:FindFirstChild("HumanoidRootPart")
				if token and root and root:IsA("BasePart") then
					local pos = root.Position
					positions[token] = { math.floor(pos.X * 10) / 10, math.floor(pos.Y * 10) / 10,
						math.floor(pos.Z * 10) / 10 }
					any = true
				end
			end
			local data = request("POST", "/positions", { p = if any then positions else {} })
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
