--!strict
-- RSPS player data: a stand-in for DataStoreService on RSPS-hosted servers.
--
-- A hosted place has no Roblox place id, so Studio refuses DataStores. When hosting,
-- RSPS points the place's server scripts here instead (see rsps/place.py), and keeps
-- the data on the host's PC. Requests go to the RSPS plugin through the
-- RSPSDataStoreBridge BindableFunction (game scripts can't make web requests); the
-- plugin swaps Studio's per-seat UserIds in keys for each player's lasting id and
-- passes them to the host.
--
-- Supported: GetDataStore / GetGlobalDataStore / GetOrderedDataStore, and on them
-- GetAsync, SetAsync, UpdateAsync, IncrementAsync, RemoveAsync, ListKeysAsync and
-- GetSortedAsync, with DataStoreKeyInfo. Versions, ListDataStoresAsync and other
-- newer APIs raise an error saying RSPS doesn't support them.

local ServerStorage = game:GetService("ServerStorage")
local bridge = ServerStorage:WaitForChild("RSPSDataStoreBridge") :: BindableFunction

local function call(req: { [string]: any }): { [string]: any }
	local result = bridge:Invoke(req)
	if type(result) ~= "table" then
		error("RSPS player data: the host didn't answer", 3)
	end
	if result.error ~= nil then
		error("RSPS player data: " .. tostring(result.error), 3)
	end
	return result
end

local function unsupported(what: string)
	return function()
		error(("RSPS player data doesn't support %s"):format(what), 2)
	end
end

local function toKey(key: any): string
	if type(key) ~= "string" and type(key) ~= "number" then
		error("DataStore keys must be strings", 3)
	end
	return tostring(key)
end

-- DataStoreKeyInfo
local function keyInfo(info: any)
	if type(info) ~= "table" then
		return nil
	end
	local userIds = if type(info.userids) == "table" then info.userids else {}
	local metadata = if type(info.metadata) == "table" then info.metadata else {}
	local o = {
		Version = tostring(info.version),
		CreatedTime = info.created,
		UpdatedTime = info.updated,
	}
	function o.GetUserIds(_self)
		return table.clone(userIds)
	end
	function o.GetMetadata(_self)
		return table.clone(metadata)
	end
	return o
end

-- DataStoreSetOptions:GetMetadata(), when given
local function metadataOf(options: any): any
	if options == nil then
		return nil
	end
	local ok, meta = pcall(function()
		return options:GetMetadata()
	end)
	return if ok and type(meta) == "table" then meta else nil
end

-- DataStorePages / DataStoreKeyPages: fetch(page) -> items, finished
local function pages(fetch: (number) -> ({ any }, boolean))
	local index = 0
	local items, finished = fetch(0)
	local p = { IsFinished = finished }
	function p.GetCurrentPage(_self)
		return table.clone(items)
	end
	function p.AdvanceToNextPageAsync(_self)
		if p.IsFinished then
			error("no more pages", 2)
		end
		index += 1
		items, finished = fetch(index)
		p.IsFinished = finished
	end
	return p
end

local function newStore(kind: string, name: string, scope: string)
	local function request(op: string, fields: { [string]: any }): { [string]: any }
		local req = { op = op, kind = kind, store = name, scope = scope }
		for k, v in fields do
			req[k] = v
		end
		return call(req)
	end
	local ordered = kind == "ordered"
	local ds = {}

	function ds.GetAsync(_self, key: any, _options: any)
		local r = request("get", { key = toKey(key) })
		if ordered then
			return r.value
		end
		return r.value, keyInfo(r.info)
	end

	function ds.SetAsync(_self, key: any, value: any, userIds: any, options: any)
		if value == nil then
			error("can't save nil; use RemoveAsync", 2)
		end
		local r = request("set", {
			key = toKey(key),
			value = value,
			userids = if type(userIds) == "table" then userIds else nil,
			metadata = metadataOf(options),
		})
		return if r.info then tostring(r.info.version) else nil
	end

	function ds.UpdateAsync(_self, key: any, transform: (any, any) -> (any, any?, any?))
		if type(transform) ~= "function" then
			error("UpdateAsync needs a function", 2)
		end
		local k = toKey(key)
		for _ = 1, 10 do
			local cur = request("get", { key = k })
			local value, userIds, metadata = transform(cur.value, if ordered then nil else keyInfo(cur.info))
			if value == nil then
				return nil -- the transform cancelled the update
			end
			local r = request("set", {
				key = k,
				value = value,
				if_version = if type(cur.info) == "table" then cur.info.version else 0,
				userids = if type(userIds) == "table" then userIds else nil,
				metadata = if type(metadata) == "table" then metadata else nil,
			})
			if not r.conflict then
				if ordered then
					return value
				end
				return value, keyInfo(r.info)
			end
			-- someone else saved it in between: run the transform again on the new value
		end
		error("UpdateAsync: the key kept changing; try again", 2)
	end

	function ds.IncrementAsync(_self, key: any, delta: number?, userIds: any, options: any)
		local r = request("increment", {
			key = toKey(key),
			delta = if delta == nil then 1 else delta,
			userids = if type(userIds) == "table" then userIds else nil,
			metadata = metadataOf(options),
		})
		return r.value
	end

	function ds.RemoveAsync(_self, key: any)
		local r = request("remove", { key = toKey(key) })
		if ordered then
			return r.value
		end
		return r.value, keyInfo(r.info)
	end

	if ordered then
		function ds.GetSortedAsync(_self, ascending: boolean, pageSize: number, minValue: number?, maxValue: number?)
			return pages(function(page)
				local r = request("sorted", {
					ascending = ascending == true,
					size = pageSize,
					min = minValue,
					max = maxValue,
					page = page,
				})
				local items = {}
				for _, item in r.items or {} do
					table.insert(items, { key = item.key, value = item.value })
				end
				return items, r.finished == true
			end)
		end
	else
		function ds.ListKeysAsync(_self, prefix: string?, pageSize: number?, _cursor: string?, _excludeDeleted: boolean?)
			return pages(function(page)
				local r = request("list", { prefix = prefix or "", size = pageSize or 50, page = page })
				local items = {}
				for _, k in r.keys or {} do
					table.insert(items, { KeyName = k })
				end
				return items, r.finished == true
			end)
		end
		ds.GetVersionAsync = unsupported("GetVersionAsync")
		ds.GetVersionAtTimeAsync = unsupported("GetVersionAtTimeAsync")
		ds.ListVersionsAsync = unsupported("ListVersionsAsync")
		ds.RemoveVersionAsync = unsupported("RemoveVersionAsync")
	end
	return ds
end

local stores: { [string]: any } = {}
local function getStore(kind: string, name: any, scope: any)
	if type(name) ~= "string" or name == "" then
		error("DataStore names must be non-empty strings", 3)
	end
	local s = if type(scope) == "string" and scope ~= "" then scope else "global"
	local id = kind .. "|" .. name .. "|" .. s
	if not stores[id] then
		stores[id] = newStore(kind, name, s)
	end
	return stores[id]
end

local service = {
	Name = "DataStoreService",
	ClassName = "DataStoreService",
	AutomaticRetry = true,
}

function service.GetDataStore(_self, name: string, scope: string?, _options: any)
	return getStore("normal", name, scope)
end

function service.GetGlobalDataStore(_self)
	return getStore("normal", "__RSPSGlobalDataStore", "global")
end

function service.GetOrderedDataStore(_self, name: string, scope: string?)
	return getStore("ordered", name, scope)
end

function service.GetRequestBudgetForRequestType(_self, _requestType: any): number
	return 1000 -- the host has no request limits
end

service.ListDataStoresAsync = unsupported("ListDataStoresAsync")

function service.IsA(_self, className: string): boolean
	return className == "DataStoreService" or className == "Instance"
end

return service
