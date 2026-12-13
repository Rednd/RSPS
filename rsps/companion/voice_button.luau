--!strict
-- RSPS voice chat (client side): a round mic button in the topbar, beside the chat button.
--
-- Studio clients can't make web requests, so the button can't reach this player's
-- launcher directly. It asks the server instead; the RSPS plugin there passes the
-- request to the host's launcher, which tells this player's launcher over the RSPS
-- connection. The player's mic state comes back as the RSPSVoice attribute
-- ("live" or "muted"), which is missing when this player isn't in voice chat, and
-- how loud the audio they're sending is as RSPSMic (0-100), so the icon fills up
-- while the mic is picking them up, like Roblox's own voice chat.

local Players = game:GetService("Players")
local ReplicatedStorage = game:GetService("ReplicatedStorage")

local localPlayer = Players.LocalPlayer
local toggle = ReplicatedStorage:WaitForChild("RSPSVoiceMute") :: RemoteEvent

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

local function refresh()
	local state = localPlayer:GetAttribute("RSPSVoice")
	button.Visible = state == "live" or state == "muted"
	local level = localPlayer:GetAttribute("RSPSMic")
	icon.Image = if state == "muted" then ICON_MUTED else liveIcon(if type(level) == "number" then level else 0)
end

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
end

GuiService:GetPropertyChangedSignal("TopbarInset"):Connect(place)
place()
