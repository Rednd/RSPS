--!strict
-- RSPS voice chat (client side): a round mic button in the topbar, beside the chat button,
-- a settings button beside it (mic sensitivity and voice volume), and a mic icon above
-- other players in voice chat that fills up while they talk.
--
-- Studio clients can't make web requests, so the button can't reach this player's
-- launcher directly. It asks the server instead; the RSPS plugin there passes the
-- request to the host's launcher, which tells this player's launcher over the RSPS
-- connection. The player's mic state comes back as the RSPSVoice attribute
-- ("live" or "muted"), which is missing when this player isn't in voice chat, and
-- how loud the audio they're sending is as RSPSMic (0-100), so the icon fills up
-- while the mic is picking them up, like Roblox's own voice chat. Every player has
-- these, so the same icons show above other players' heads. The player's launcher
-- settings come back as RSPSSens (mic sensitivity, 1-10), RSPSGain (mic volume, percent)
-- and RSPSVol (voice volume, percent); the panel changes them through the
-- RSPSVoiceSettings remote.

local Players = game:GetService("Players")
local ReplicatedStorage = game:GetService("ReplicatedStorage")

local localPlayer = Players.LocalPlayer
local toggle = ReplicatedStorage:WaitForChild("RSPSVoiceMute") :: RemoteEvent
local changeSetting = ReplicatedStorage:WaitForChild("RSPSVoiceSettings", 10) :: RemoteEvent?
local blockVoice = ReplicatedStorage:WaitForChild("RSPSVoiceBlock", 10) :: RemoteEvent?

-- Roblox's own voice chat mic icons, shipped with Studio (no upload needed): a muted
-- mic, and a mic whose green fill shows the level, in steps of 20
local ICON_MUTED = "rbxasset://textures/ui/VoiceChat/MicLight/Muted.png"
local function liveIcon(level: number): string
	local step = math.clamp(math.floor(level / 20 + 0.5) * 20, 0, 100)
	return ("rbxasset://textures/ui/VoiceChat/MicLight/Unmuted%d.png"):format(step)
end
local ICON_LIVE = liveIcon(0)
-- Roblox's topbar buttons: 44 px circles, 12 px below the top, 8 px apart
local SIZE = 44
local TOP = 12
local GAP = 8

local gui = Instance.new("ScreenGui")
gui.Name = "RSPSVoice"
gui.ResetOnSpawn = false
gui.DisplayOrder = 5
gui.IgnoreGuiInset = true -- positions below are in full-screen coordinates, like TopbarInset

-- styled like Roblox's topbar buttons: dark translucent circle, white icon
local button = Instance.new("ImageButton")
button.Name = "Mic"
button.Size = UDim2.fromOffset(SIZE, SIZE)
button.BackgroundColor3 = Color3.fromRGB(18, 18, 21)
button.BackgroundTransparency = 0.1
button.BorderSizePixel = 0
button.AutoButtonColor = false
button.Image = ""
button.Visible = false
button.Parent = gui
local corner = Instance.new("UICorner")
corner.CornerRadius = UDim.new(1, 0)
corner.Parent = button

local icon = Instance.new("ImageLabel")
icon.Name = "Icon"
icon.AnchorPoint = Vector2.new(0.5, 0.5)
icon.Position = UDim2.fromScale(0.5, 0.5)
icon.Size = UDim2.fromScale(0.78, 0.78)
icon.BackgroundTransparency = 1
icon.Image = ICON_LIVE
icon.ScaleType = Enum.ScaleType.Fit
icon.Parent = button

button.MouseEnter:Connect(function()
	button.BackgroundColor3 = Color3.fromRGB(45, 46, 52)
end)
button.MouseLeave:Connect(function()
	button.BackgroundColor3 = Color3.fromRGB(18, 18, 21)
end)

-- Settings button and panel ---------------------------------------------------

local GEAR = "rbxasset://textures/ui/Settings/MenuBarIcons/GameSettingsTab.png"
local SENS_MAX = 10
local VOL_MAX = 200
local VOL_STEP = 10

local gear = Instance.new("ImageButton")
gear.Name = "VoiceSettings"
gear.Size = UDim2.fromOffset(SIZE, SIZE)
gear.BackgroundColor3 = Color3.fromRGB(18, 18, 21)
gear.BackgroundTransparency = 0.1
gear.BorderSizePixel = 0
gear.AutoButtonColor = false
gear.Image = ""
gear.Visible = false
gear.Parent = gui
corner:Clone().Parent = gear
local gearIcon = icon:Clone()
gearIcon.Image = GEAR
gearIcon.Size = UDim2.fromScale(0.55, 0.55)
gearIcon.Parent = gear
gear.MouseEnter:Connect(function()
	gear.BackgroundColor3 = Color3.fromRGB(45, 46, 52)
end)
gear.MouseLeave:Connect(function()
	gear.BackgroundColor3 = Color3.fromRGB(18, 18, 21)
end)

local panel = Instance.new("Frame")
panel.Name = "Panel"
panel.Size = UDim2.fromOffset(340, 142)
panel.BackgroundColor3 = Color3.fromRGB(18, 18, 21)
panel.BackgroundTransparency = 0.1
panel.BorderSizePixel = 0
panel.Visible = false
panel.Parent = gui
local panelCorner = Instance.new("UICorner")
panelCorner.CornerRadius = UDim.new(0, 10)
panelCorner.Parent = panel
local pad = Instance.new("UIPadding")
pad.PaddingLeft = UDim.new(0, 12)
pad.PaddingRight = UDim.new(0, 10)
pad.PaddingTop = UDim.new(0, 8)
pad.PaddingBottom = UDim.new(0, 8)
pad.Parent = panel
local rows = Instance.new("UIListLayout")
rows.Padding = UDim.new(0, 6)
rows.SortOrder = Enum.SortOrder.LayoutOrder
rows.Parent = panel

local function label(parent: Instance, value: string, size: UDim2, align: Enum.TextXAlignment): TextLabel
	local t = Instance.new("TextLabel")
	t.BackgroundTransparency = 1
	t.Size = size
	t.Font = Enum.Font.GothamMedium
	t.TextSize = 15
	t.TextColor3 = Color3.new(1, 1, 1)
	t.TextXAlignment = align
	t.Text = value
	t.TextTruncate = Enum.TextTruncate.AtEnd -- never run on under the buttons
	t.Parent = parent
	return t
end

-- one row: a name and a hint, then [-] value [+]
local function settingRow(order: number, name: string, hint: string, onStep: (number) -> ()): TextLabel
	local row = Instance.new("Frame")
	row.BackgroundTransparency = 1
	row.Size = UDim2.new(1, 0, 0, 38)
	row.LayoutOrder = order
	row.Parent = panel
	-- text on the left, the [-] value [+] controls in the right 110 px, with a gap between
	label(row, name, UDim2.new(1, -122, 0, 20), Enum.TextXAlignment.Left).Name = "Label"
	local sub = label(row, hint, UDim2.new(1, -122, 0, 14), Enum.TextXAlignment.Left)
	sub.Name = "Hint"
	sub.Position = UDim2.fromOffset(0, 21)
	sub.TextSize = 11
	sub.Font = Enum.Font.Gotham
	sub.TextColor3 = Color3.fromRGB(170, 170, 175)
	local value = label(row, "-", UDim2.fromOffset(44, 38), Enum.TextXAlignment.Center)
	value.Name = "Value"
	value.Position = UDim2.new(1, -78, 0, 0)
	for _, delta in { -1, 1 } do
		local b = Instance.new("TextButton")
		b.Name = if delta < 0 then "Down" else "Up"
		b.Size = UDim2.fromOffset(30, 30)
		b.Position = UDim2.new(1, if delta < 0 then -110 else -32, 0, 4)
		b.BackgroundColor3 = Color3.fromRGB(45, 46, 52)
		b.BorderSizePixel = 0
		b.Font = Enum.Font.GothamBold
		b.TextSize = 18
		b.TextColor3 = Color3.new(1, 1, 1)
		b.Text = if delta < 0 then "\u{2212}" else "+"
		local c = Instance.new("UICorner")
		c.CornerRadius = UDim.new(1, 0)
		c.Parent = b
		b.Parent = row
		b.Activated:Connect(function()
			onStep(delta)
		end)
	end
	return value
end

-- shown: the launcher's values (attributes), or a value just asked for until they catch up
local shown: { [string]: number? } = {}
local askedAt: { [string]: number } = {}

local function current(kind: string): number?
	if askedAt[kind] and os.clock() - askedAt[kind] < 1.5 then
		return shown[kind]
	end
	local attr = if kind == "sens" then "RSPSSens" elseif kind == "gain" then "RSPSGain" else "RSPSVol"
	local v = localPlayer:GetAttribute(attr)
	return if type(v) == "number" then v else nil
end

local sensValue: TextLabel, gainValue: TextLabel, volValue: TextLabel

local function showValues()
	sensValue.Text = if shown.sens then tostring(shown.sens) else "-"
	gainValue.Text = if shown.gain then tostring(shown.gain) .. "%" else "-"
	volValue.Text = if shown.vol then tostring(shown.vol) .. "%" else "-"
end

local function step(kind: string, delta: number)
	local now = current(kind)
	if not now or not changeSetting then
		return
	end
	local new = if kind == "sens"
		then math.clamp(now + delta, 1, SENS_MAX)
		else math.clamp(now + delta * VOL_STEP, 0, VOL_MAX)
	if new ~= now then
		shown[kind] = new
		askedAt[kind] = os.clock()
		showValues()
		changeSetting:FireServer(kind, new)
	end
end

sensValue = settingRow(1, "Mic sensitivity", "higher picks up quieter speech", function(d)
	step("sens", d)
end)
gainValue = settingRow(2, "Mic volume", "how loud you are to others", function(d)
	step("gain", d)
end)
volValue = settingRow(3, "Voice volume", "everyone else, for you", function(d)
	step("vol", d)
end)

local function refresh()
	local state = localPlayer:GetAttribute("RSPSVoice")
	button.Visible = state == "live" or state == "muted"
	local level = localPlayer:GetAttribute("RSPSMic")
	icon.Image = if state == "muted" then ICON_MUTED else liveIcon(if type(level) == "number" then level else 0)
	-- the settings button needs a launcher that reports its settings
	gear.Visible = button.Visible and changeSetting ~= nil and type(localPlayer:GetAttribute("RSPSSens")) == "number"
	if not gear.Visible then
		panel.Visible = false
	end
	shown.sens, shown.gain, shown.vol = current("sens"), current("gain"), current("vol")
	showValues()
end

gear.Activated:Connect(function()
	panel.Visible = not panel.Visible
end)

local last = 0
button.Activated:Connect(function()
	local now = os.clock()
	if now - last < 0.3 then
		return
	end
	last = now
	toggle:FireServer()
end)

localPlayer:GetAttributeChangedSignal("RSPSVoice"):Connect(refresh)
localPlayer:GetAttributeChangedSignal("RSPSMic"):Connect(refresh)
localPlayer:GetAttributeChangedSignal("RSPSSens"):Connect(refresh)
localPlayer:GetAttributeChangedSignal("RSPSVol"):Connect(refresh)
localPlayer:GetAttributeChangedSignal("RSPSGain"):Connect(refresh)
refresh()
gui.Parent = localPlayer:WaitForChild("PlayerGui")

-- Keep the button in the topbar, just right of Roblox's own buttons (menu, chat).
-- GuiService.TopbarInset is the free part of the topbar, in full-screen coordinates.
local GuiService = game:GetService("GuiService")

local function place()
	local ok, inset = pcall(function()
		return GuiService.TopbarInset
	end)
	if ok and typeof(inset) == "Rect" and inset.Height > 0 then
		-- line up with Roblox's buttons: same size and top edge (smaller only if the topbar is)
		local size = math.min(SIZE, inset.Height)
		local top = math.clamp(inset.Height - size - 2, 0, TOP)
		button.Size = UDim2.fromOffset(size, size)
		button.Position = UDim2.fromOffset(inset.Min.X + GAP, inset.Min.Y + top)
	else
		button.Size = UDim2.fromOffset(SIZE, SIZE)
		button.Position = UDim2.fromOffset(12, 64)
	end
	-- the settings button right of the mic, and its panel below them
	gear.Size = button.Size
	gear.Position = button.Position + UDim2.fromOffset(button.Size.X.Offset + GAP, 0)
	panel.Position = button.Position + UDim2.fromOffset(0, button.Size.Y.Offset + GAP)
end

GuiService:GetPropertyChangedSignal("TopbarInset"):Connect(place)
place()

-- Mic icons above other players in voice chat -----------------------------------
-- Their RSPSVoice / RSPSMic attributes replicate to everyone: the same icons as the
-- mic button, on a small dark circle above the head. The icon only shows while they're
-- being heard (RSPSMic above 0, which already takes their mic sensitivity into account)
-- and hides once they've gone quiet. Muting while talking shows the muted mic briefly
-- before it hides; muting while already hidden shows nothing. Players beyond the host's
-- voice range (the Range attribute on RSPSVoiceMute) can't be heard, so theirs is hidden.
--
-- Clicking a player's icon mutes them just for you (and clicking again unmutes): the host
-- stops sending you their voice. While they're muted for you, their icon still comes up
-- when they talk, as a muted mic on red, so you can find it to unmute them.

local BLOCKED_BG = Color3.fromRGB(190, 40, 40)
local NORMAL_BG = Color3.fromRGB(18, 18, 21)

-- is `p` muted for this player? (RSPSVoiceBlocked on us: ",<UserId>,<UserId>,")
local function isBlocked(p: Player): boolean
	local list = localPlayer:GetAttribute("RSPSVoiceBlocked")
	return type(list) == "string" and list:find("," .. p.UserId .. ",", 1, true) ~= nil
end

-- the name RSPS gave them (RSPSName, also changed by /nick), else Roblox's
local function nameOf(p: Player): string
	local name = p:GetAttribute("RSPSName")
	return if type(name) == "string" and name ~= "" then name else p.DisplayName
end

local function notify(text: string)
	pcall(function()
		game:GetService("StarterGui"):SetCore("SendNotification", { Title = "Voice chat", Text = text, Duration = 4 })
	end)
end

local QUIET_HOLD = 0.25 -- seconds the icon stays after their level drops to 0
local MUTE_SHOW = 1.5 -- seconds the muted mic shows after muting mid-speech

local heads: { [Player]: BillboardGui } = {}
-- per player: when they were last heard, and until when the muted mic shows
local lastHeard: { [Player]: number } = {}
local mutedUntil: { [Player]: number } = {}

local function headIcon(p: Player): BillboardGui
	local b = heads[p]
	if b and b.Parent then
		return b
	end
	b = Instance.new("BillboardGui")
	b.Name = "RSPSVoiceHead"
	b.ResetOnSpawn = false
	b.Enabled = false
	b.Size = UDim2.fromOffset(30, 30)
	b.StudsOffsetWorldSpace = Vector3.new(0, 2.6, 0)
	b.LightInfluence = 0
	b.MaxDistance = 150
	b.Active = true -- clickable: mute them for yourself
	local bg = Instance.new("TextButton")
	bg.Name = "Back"
	bg.Text = ""
	bg.AutoButtonColor = false
	bg.Size = UDim2.fromScale(1, 1)
	bg.BackgroundColor3 = NORMAL_BG
	bg.BackgroundTransparency = 0.25
	bg.BorderSizePixel = 0
	bg.Parent = b
	bg.Activated:Connect(function()
		if not blockVoice or p.Parent ~= Players then
			return
		end
		local mute = not isBlocked(p)
		blockVoice:FireServer(p, mute)
		notify(if mute
			then ("Muted %s for you. Click their icon again to unmute."):format(nameOf(p))
			else ("Unmuted %s."):format(nameOf(p)))
	end)
	local c = Instance.new("UICorner")
	c.CornerRadius = UDim.new(1, 0)
	c.Parent = bg
	local img = Instance.new("ImageLabel")
	img.Name = "Icon"
	img.AnchorPoint = Vector2.new(0.5, 0.5)
	img.Position = UDim2.fromScale(0.5, 0.5)
	img.Size = UDim2.fromScale(0.8, 0.8)
	img.BackgroundTransparency = 1
	img.ScaleType = Enum.ScaleType.Fit
	img.Parent = bg
	b.Parent = localPlayer:WaitForChild("PlayerGui")
	heads[p] = b
	return b
end

-- how far apart two characters are, measured like the host does (root parts)
local function distanceTo(character: Model): number?
	local mine = localPlayer.Character
	local a = mine and mine:FindFirstChild("HumanoidRootPart")
	local b = character:FindFirstChild("HumanoidRootPart")
	if a and b and a:IsA("BasePart") and b:IsA("BasePart") then
		return (a.Position - b.Position).Magnitude
	end
	return nil
end

local function dropHead(p: Player)
	local b = heads[p]
	if b then
		b:Destroy()
		heads[p] = nil
	end
	lastHeard[p] = nil
	mutedUntil[p] = nil
end

Players.PlayerRemoving:Connect(dropHead)

task.spawn(function()
	while true do
		task.wait(0.1)
		for _, p in Players:GetPlayers() do
			if p == localPlayer then
				continue
			end
			local state = p:GetAttribute("RSPSVoice")
			local character = p.Character
			local head = character and (character:FindFirstChild("Head") or character:FindFirstChild("HumanoidRootPart"))
			if (state ~= "live" and state ~= "muted") or not head or not head:IsA("BasePart") then
				dropHead(p)
				continue
			end
			local b = headIcon(p)
			if b.Adornee ~= head then
				b.Adornee = head
			end
			local now = os.clock()
			local level = p:GetAttribute("RSPSMic")
			level = if type(level) == "number" then level else 0
			local blocked = isBlocked(p)
			local show, want = false, ICON_MUTED
			if state == "live" then
				mutedUntil[p] = nil
				if level > 0 then
					lastHeard[p] = now
				end
				show = lastHeard[p] ~= nil and now - lastHeard[p] < QUIET_HOLD
				want = if blocked then ICON_MUTED else liveIcon(level)
				-- out of voice range: you can't hear them, so no icon
				local range = toggle:GetAttribute("Range")
				local distance = character and distanceTo(character)
				if show and type(range) == "number" and distance and distance >= range then
					show = false
				end
			else
				-- just muted: show it briefly only if the icon was up (they were talking)
				if mutedUntil[p] == nil then
					mutedUntil[p] = if b.Enabled then now + MUTE_SHOW else 0
				end
				lastHeard[p] = nil
				show = now < (mutedUntil[p] :: number)
			end
			local img = b:FindFirstChild("Icon", true) :: ImageLabel
			if img.Image ~= want then
				img.Image = want
			end
			local back = b:FindFirstChild("Back") :: TextButton
			local color = if blocked then BLOCKED_BG else NORMAL_BG
			if back.BackgroundColor3 ~= color then
				back.BackgroundColor3 = color
			end
			if b.Enabled ~= show then
				b.Enabled = show
			end
		end
	end
end)
