--!strict
-- RSPS companion (server side): chat relay + player names for Roblox Studio local servers.
--
-- Studio's local servers receive TextChatService messages but never deliver them,
-- so chat is relayed through these RemoteEvents instead. Players can be named by the
-- RSPS host (via the RSPS Studio plugin) or with /nick <name>.
--
-- This script is injected automatically by the RSPS Studio plugin on RSPS-hosted
-- servers. It can also be added to a place by hand (see README). Don't publish a game
-- with it: messages bypass Roblox's text filter.

local Players = game:GetService("Players")
local ReplicatedStorage = game:GetService("ReplicatedStorage")
local StarterPlayer = game:GetService("StarterPlayer")
local TextChatService = game:GetService("TextChatService")

if ReplicatedStorage:FindFirstChild("RSPSCompanion") then
	return -- already running (e.g. added by hand and by the plugin)
end

local MAX_LEN = 200
local MIN_INTERVAL = 0.4
local MAX_NAME = 20

local folder = Instance.new("Folder")
folder.Name = "RSPSCompanion"
local say = Instance.new("RemoteEvent")
say.Name = "Say"
say.Parent = folder
local show = Instance.new("RemoteEvent")
show.Name = "Show"
show.Parent = folder
folder.Parent = ReplicatedStorage

-- When added by hand, the client script ships as a child of this one.
local bundledClient = script:FindFirstChild("RSPSCompanionClient")
if bundledClient then
	local spScripts = StarterPlayer:WaitForChild("StarterPlayerScripts")
	if not spScripts:FindFirstChild("RSPSCompanionClient") then
		bundledClient:Clone().Parent = spScripts
	end
end

local lastSent: { [Player]: number } = {}

local function nameOf(p: Player): string
	local n = p:GetAttribute("RSPSName")
	if type(n) == "string" and n ~= "" then
		return n
	end
	return p.DisplayName
end

local function applyName(p: Player)
	local char = p.Character
	local hum = char and char:FindFirstChildOfClass("Humanoid")
	if hum then
		hum.DisplayName = nameOf(p)
	end
end

local function system(text: string, target: Player?)
	local msg = { kind = "system", text = text }
	if target then
		show:FireClient(target, msg)
	else
		show:FireAllClients(msg)
	end
end

local function cleanName(s: string): string
	s = s:gsub("[%c<>&\"']", "")
	s = s:gsub("^%s+", "")
	s = s:gsub("%s+$", "")
	return s:sub(1, MAX_NAME)
end

-- On an RSPS-hosted server the plugin checks names against the master's reserved names.
local function nameAllowed(p: Player, name: string): boolean
	local check = game:GetService("ServerStorage"):FindFirstChild("RSPSNameAllowed")
	if not (check and check:IsA("BindableFunction")) then
		return true
	end
	local ok, allowed = pcall(function()
		return (check :: BindableFunction):Invoke(p, name)
	end)
	return not ok or allowed ~= false
end

local function setName(p: Player, newName: string, announce: boolean): boolean
	newName = cleanName(newName)
	if newName == "" then
		return false
	end
	if not nameAllowed(p, newName) then
		system("The name " .. newName .. " is reserved on this server's master.", p)
		return true
	end
	local old = nameOf(p)
	p:SetAttribute("RSPSName", newName)
	applyName(p)
	if announce and old ~= newName then
		system(old .. " is now known as " .. newName)
	end
	return true
end

local function track(p: Player)
	p.CharacterAdded:Connect(function(char)
		local hum = char:WaitForChild("Humanoid", 10) :: Humanoid?
		if hum then
			hum.DisplayName = nameOf(p)
		end
	end)
	p:GetAttributeChangedSignal("RSPSName"):Connect(function()
		applyName(p)
	end)
	applyName(p)
	-- give the RSPS host a moment to supply the player's name before announcing
	task.delay(2, function()
		if p.Parent then
			system(nameOf(p) .. " joined")
		end
	end)
end

Players.PlayerAdded:Connect(track)
for _, p in Players:GetPlayers() do
	track(p)
end
Players.PlayerRemoving:Connect(function(p)
	lastSent[p] = nil
	system(nameOf(p) .. " left")
end)

local function handle(p: Player, text: string)
	local nick = text:match("^%s*/nick%s+(.+)$") or text:match("^%s*/name%s+(.+)$")
	if nick then
		if not setName(p, nick, true) then
			system("Usage: /nick <name>", p)
		end
		return
	end
	if text:match("^%s*/nick%s*$") or text:match("^%s*/name%s*$") then
		system("Usage: /nick <name>", p)
		return
	end
	show:FireAllClients({ kind = "chat", player = p, name = nameOf(p), text = text })
end

say.OnServerEvent:Connect(function(p: Player, text: any)
	if type(text) ~= "string" then
		return
	end
	local now = os.clock()
	if lastSent[p] and now - lastSent[p] < MIN_INTERVAL then
		return
	end
	lastSent[p] = now
	text = text:gsub("%c", " "):sub(1, MAX_LEN)
	if text:match("^%s*$") then
		return
	end
	handle(p, text)
end)

-- /nick as a real chat command, so the chat bar doesn't treat it as unknown
local commands = TextChatService:FindFirstChild("TextChatCommands")
if commands then
	local cmd = Instance.new("TextChatCommand")
	cmd.Name = "RSPSNickCommand"
	cmd.PrimaryAlias = "/nick"
	cmd.SecondaryAlias = "/name"
	cmd.Parent = commands
end

-- Normal delivery doesn't work on Studio local servers; block it so a message can
-- never show up twice if a future Studio version starts delivering it.
task.spawn(function()
	local channels = TextChatService:WaitForChild("TextChannels", 30)
	local general = channels and channels:WaitForChild("RBXGeneral", 30)
	if general then
		(general :: TextChannel).ShouldDeliverCallback = function()
			return false
		end
	end
end)
