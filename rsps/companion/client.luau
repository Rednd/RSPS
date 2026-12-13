--!strict
-- RSPS companion (client side): sends chat through the server relay and shows
-- relayed messages in the normal chat window and as bubbles. Also shows RSPS names
-- in place of Studio's Player1, Player2, ... in the game's own text (see below).

local Players = game:GetService("Players")
local ReplicatedStorage = game:GetService("ReplicatedStorage")
local StarterGui = game:GetService("StarterGui")
local TextChatService = game:GetService("TextChatService")
local UserInputService = game:GetService("UserInputService")

local localPlayer = Players.LocalPlayer

local folder = ReplicatedStorage:WaitForChild("RSPSCompanion")
local say = folder:WaitForChild("Say") :: RemoteEvent
local show = folder:WaitForChild("Show") :: RemoteEvent

local COLORS = { "#F5CD30", "#57A6FF", "#4CD964", "#FF7A59", "#C08CFF", "#FF6FB5", "#3FD9D3", "#FFA94D" }

local function escape(s: string): string
	return (s:gsub("&", "&amp;"):gsub("<", "&lt;"):gsub(">", "&gt;"):gsub('"', "&quot;"):gsub("'", "&apos;"))
end

local function colorFor(name: string): string
	local h = 0
	for i = 1, #name do
		h = (h * 31 + name:byte(i)) % 2147483647
	end
	return COLORS[h % #COLORS + 1]
end

local function nameOf(p: Player): string
	local n = p:GetAttribute("RSPSName")
	if type(n) == "string" and n ~= "" then
		return n
	end
	return p.DisplayName
end

-- Each letter a step around the color wheel; `offset` (0-1) turns the wheel.
local function rainbow(name: string, offset: number): string
	local ok, out = pcall(function()
		local parts, n, i = {}, math.max(utf8.len(name) or 1, 1), 0
		for _, code in utf8.codes(name) do
			local color = Color3.fromHSV((i / n + offset) % 1, 0.7, 1)
			table.insert(parts, ('<font color="#%s">%s</font>'):format(color:ToHex(), escape(utf8.char(code))))
			i += 1
		end
		return table.concat(parts)
	end)
	return ok and out or escape(name)
end

-- A name in rich text: the admin-set color ("#RRGGBB" or "rainbow") if the player has one,
-- otherwise a color picked from the name.
local function prefix(name: string, p: Player?, offset: number?): string
	local custom = p and p:GetAttribute("RSPSColor")
	if custom == "rainbow" then
		return "<b>" .. rainbow(name, offset or 0) .. "</b>"
	end
	local color = type(custom) == "string" and custom:match("^#%x%x%x%x%x%x$") or colorFor(name)
	return ('<font color="%s"><b>%s</b></font>'):format(color, escape(name))
end

-- Studio names every player Player1, Player2, ..., and no script (not even the RSPS plugin)
-- may rename a Player, so a game's own chat, leaderboards and name tags show those names.
-- This swaps them for RSPS names in the text this player sees. Whole words only: Player1
-- inside Player10 or xPlayer1 is left alone. Display only: the game's data is untouched.
local rsps: { [string]: string } = {}   -- Studio name -> RSPS name
local function swapNames(text: string): string
	if not text:find("Player%d") then
		return text
	end
	return (text:gsub("%f[%w]Player%d+%f[%W]", function(w)
		return rsps[w]
	end))
end

local general: TextChannel? = nil
task.spawn(function()
	general = TextChatService:WaitForChild("TextChannels"):WaitForChild("RBXGeneral") :: TextChannel
end)

-- Outgoing: every message typed in the chat bar also goes through the relay.
local recent: { [string]: number } = {}
local function send(text: string)
	-- the command hook and SendingMessage can both fire for /nick; send once
	local now = os.clock()
	if recent[text] and now - recent[text] < 0.5 then
		return
	end
	recent[text] = now
	say:FireServer(text)
end

TextChatService.SendingMessage:Connect(function(message: TextChatMessage)
	if message.Text and message.Text ~= "" then
		send(message.Text)
	end
end)

task.spawn(function()
	local commands = TextChatService:WaitForChild("TextChatCommands", 10)
	local cmd = commands and commands:WaitForChild("RSPSNickCommand", 10) :: TextChatCommand?
	if cmd then
		cmd.Triggered:Connect(function(_source, text)
			send(text)
		end)
	end
end)

-- Studio shows the sender's own message locally right away (it is never delivered).
-- Show that copy under the RSPS name; the relayed copy is skipped for the sender.
-- Messages a game posts to the chat get RSPS names too.
TextChatService.OnIncomingMessage = function(message: TextChatMessage)
	local props: TextChatMessageProperties? = nil
	local source = message.TextSource
	if source and source.UserId == localPlayer.UserId then
		props = Instance.new("TextChatMessageProperties")
		props.PrefixText = prefix(nameOf(localPlayer), localPlayer) .. ":"
	elseif message.PrefixText and swapNames(message.PrefixText) ~= message.PrefixText then
		props = Instance.new("TextChatMessageProperties")
		props.PrefixText = swapNames(message.PrefixText)
	end
	local text = message.Text or ""
	if swapNames(text) ~= text then
		props = props or Instance.new("TextChatMessageProperties")
		props.Text = swapNames(text)
	end
	return props
end

-- Incoming relayed messages.
show.OnClientEvent:Connect(function(msg: any)
	if type(msg) ~= "table" or type(msg.text) ~= "string" then
		return
	end
	local channel = general
	if not channel then
		return
	end
	if msg.kind == "chat" then
		local p = msg.player
		if p ~= localPlayer then
			channel:DisplaySystemMessage(
				('%s: <font color="#FFFFFF">%s</font>'):format(
					prefix(tostring(msg.name), typeof(p) == "Instance" and p:IsA("Player") and p or nil),
					escape(msg.text)
				)
			)
		end
		-- the sender's own bubble already comes from Studio's local copy of the message
		local head = p ~= localPlayer and typeof(p) == "Instance" and p:IsA("Player") and p.Character
			and p.Character:FindFirstChild("Head")
		if head then
			pcall(function()
				TextChatService:DisplayBubble(head, msg.text)
			end)
		end
	else
		channel:DisplaySystemMessage(('<font color="#AAAAAA"><i>%s</i></font>'):format(escape(msg.text)))
	end
end)

-- Player list: Roblox's built-in list can't show custom names, so replace it.
local function hideCoreList()
	for _ = 1, 20 do
		if pcall(function()
			StarterGui:SetCoreGuiEnabled(Enum.CoreGuiType.PlayerList, false)
		end) then
			return
		end
		task.wait(0.5)
	end
end
task.spawn(hideCoreList)

local gui = Instance.new("ScreenGui")
gui.Name = "RSPSPlayerList"
gui.ResetOnSpawn = false
gui.DisplayOrder = 5
local frame = Instance.new("Frame")
frame.AnchorPoint = Vector2.new(1, 0)
frame.Position = UDim2.new(1, -10, 0, 10)
frame.AutomaticSize = Enum.AutomaticSize.Y
frame.BackgroundColor3 = Color3.fromRGB(25, 25, 25)
frame.BackgroundTransparency = 0.3
frame.BorderSizePixel = 0
frame.Parent = gui
local corner = Instance.new("UICorner")
corner.CornerRadius = UDim.new(0, 6)
corner.Parent = frame
local pad = Instance.new("UIPadding")
pad.PaddingTop, pad.PaddingBottom = UDim.new(0, 6), UDim.new(0, 6)
pad.PaddingLeft, pad.PaddingRight = UDim.new(0, 8), UDim.new(0, 8)
pad.Parent = frame
local layout = Instance.new("UIListLayout")
layout.SortOrder = Enum.SortOrder.LayoutOrder
layout.Padding = UDim.new(0, 2)
layout.Parent = frame
gui.Parent = localPlayer:WaitForChild("PlayerGui")

local NAME_W, STAT_W, ROW_H = 150, 60, 20

local function label(parent: Instance, text: string, width: number, rich: boolean, bold: boolean, align)
	local l = Instance.new("TextLabel")
	l.BackgroundTransparency = 1
	l.Size = UDim2.fromOffset(width, ROW_H)
	l.Font = bold and Enum.Font.GothamBold or Enum.Font.Gotham
	l.TextSize = 14
	l.TextColor3 = Color3.new(1, 1, 1)
	l.TextXAlignment = align or Enum.TextXAlignment.Left
	l.TextTruncate = Enum.TextTruncate.AtEnd
	l.RichText = rich
	l.Text = text
	l.Parent = parent
	return l
end

local function statNames(): { string }
	local names, seen = {}, {}
	for _, p in Players:GetPlayers() do
		local ls = p:FindFirstChild("leaderstats")
		if ls then
			for _, v in ls:GetChildren() do
				if v:IsA("ValueBase") and not seen[v.Name] then
					seen[v.Name] = true
					table.insert(names, v.Name)
				end
			end
		end
	end
	return names
end

local dirty = true
local rainbowRows: { { label: TextLabel, player: Player, suffix: string } } = {}
local function rebuild()
	table.clear(rainbowRows)
	for _, c in frame:GetChildren() do
		if c:IsA("Frame") then
			c:Destroy()
		end
	end
	local stats = statNames()
	frame.Size = UDim2.fromOffset(NAME_W + STAT_W * #stats + 16, 0)
	local function row(order: number)
		local r = Instance.new("Frame")
		r.BackgroundTransparency = 1
		r.Size = UDim2.fromOffset(NAME_W + STAT_W * #stats, ROW_H)
		r.LayoutOrder = order
		local h = Instance.new("UIListLayout")
		h.FillDirection = Enum.FillDirection.Horizontal
		h.SortOrder = Enum.SortOrder.LayoutOrder
		h.Parent = r
		r.Parent = frame
		return r
	end
	local header = row(0)
	label(header, ("Players (%d)"):format(#Players:GetPlayers()), NAME_W, false, true)
	for _, s in stats do
		label(header, s, STAT_W, false, true, Enum.TextXAlignment.Right)
	end
	local list = Players:GetPlayers()
	table.sort(list, function(a, b)
		return nameOf(a):lower() < nameOf(b):lower()
	end)
	for i, p in list do
		local r = row(i)
		local name = nameOf(p)
		local suffix = p == localPlayer and ' <font color="#AAAAAA">(you)</font>' or ""
		local l = label(r, prefix(name, p) .. suffix, NAME_W, true, false)
		if p:GetAttribute("RSPSColor") == "rainbow" then
			table.insert(rainbowRows, { label = l, player = p, suffix = suffix })
		end
		local ls = p:FindFirstChild("leaderstats")
		for _, s in stats do
			local v = ls and ls:FindFirstChild(s)
			label(r, v and tostring((v :: any).Value) or "", STAT_W, false, false, Enum.TextXAlignment.Right)
		end
	end
	dirty = false
end

local function markDirty()
	dirty = true
end

local function watch(p: Player)
	p:GetAttributeChangedSignal("RSPSName"):Connect(markDirty)
	p:GetAttributeChangedSignal("RSPSColor"):Connect(markDirty)
	p.ChildAdded:Connect(markDirty)
	p.DescendantAdded:Connect(function(d)
		if d:IsA("ValueBase") then
			d.Changed:Connect(markDirty)
			markDirty()
		end
	end)
	for _, d in p:GetDescendants() do
		if d:IsA("ValueBase") then
			d.Changed:Connect(markDirty)
		end
	end
	markDirty()
end
Players.PlayerAdded:Connect(watch)
Players.PlayerRemoving:Connect(markDirty)
for _, p in Players:GetPlayers() do
	watch(p)
end

-- Game text: labels and buttons in this player's UI and in the world (name tags, signs).
-- Text boxes are left alone, so nothing a player types gets changed.
local raw = setmetatable({}, { __mode = "k" }) :: { [Instance]: string }   -- the game's own text
local shown = setmetatable({}, { __mode = "k" }) :: { [Instance]: string } -- what we put there

local function fixText(obj: any)
	local t = obj.Text
	if t ~= shown[obj] then
		raw[obj] = t -- the game set it
	end
	local new = swapNames(raw[obj])
	if new ~= t then
		shown[obj] = new
		obj.Text = new
	end
end

local function hookText(obj: Instance)
	if raw[obj] == nil and (obj:IsA("TextLabel") or obj:IsA("TextButton")) then
		raw[obj] = (obj :: any).Text
		obj:GetPropertyChangedSignal("Text"):Connect(function()
			fixText(obj)
		end)
		fixText(obj)
	end
end

local function refreshNames()
	table.clear(rsps)
	for _, p in Players:GetPlayers() do
		local n = p:GetAttribute("RSPSName")
		if type(n) == "string" and n ~= "" and n ~= p.Name then
			rsps[p.Name] = n
		end
	end
	for obj in raw do
		fixText(obj)
	end
end

local function watchNames(p: Player)
	p:GetAttributeChangedSignal("RSPSName"):Connect(refreshNames)
	refreshNames()
end
Players.PlayerAdded:Connect(watchNames)
Players.PlayerRemoving:Connect(function()
	task.defer(refreshNames)
end)
for _, p in Players:GetPlayers() do
	watchNames(p)
end

for _, root in { localPlayer:WaitForChild("PlayerGui"), workspace } do
	root.DescendantAdded:Connect(hookText)
	for _, d in root:GetDescendants() do
		hookText(d)
	end
end

UserInputService.InputBegan:Connect(function(input, processed)
	if not processed and input.KeyCode == Enum.KeyCode.Tab then
		frame.Visible = not frame.Visible
	end
end)

while true do
	if dirty then
		rebuild()
	end
	-- rainbow names drift slowly around the color wheel
	local offset = (os.clock() * 0.15) % 1
	for _, row in rainbowRows do
		row.label.Text = prefix(nameOf(row.player), row.player, offset) .. row.suffix
	end
	task.wait(0.1)
end
