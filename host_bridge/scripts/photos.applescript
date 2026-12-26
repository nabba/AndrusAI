-- Read-only Photos operations for the host bridge (see host_bridge/command_policy.py).
-- Values arrive as arguments and are only ever used as data.
--
--   albums
--   count
--   album-count <album>
--   recent <how many>

on run argv
	set operation to item 1 of argv
	if operation is "albums" then
		return albumNames()
	else if operation is "count" then
		tell application "Photos" to return (count of every media item) as text
	else if operation is "album-count" then
		return albumCount(item 2 of argv)
	else if operation is "recent" then
		return recentItems((item 2 of argv) as integer)
	end if
	error "unknown operation"
end run

on joinLines(theLines)
	set AppleScript's text item delimiters to linefeed
	return theLines as text
end joinLines

on albumNames()
	set found to {}
	tell application "Photos"
		repeat with a in albums
			set end of found to (name of a as text)
		end repeat
	end tell
	return joinLines(found)
end albumNames

on albumCount(albumName)
	tell application "Photos"
		try
			set a to album albumName
			return (count of media items of a) as text
		on error
			return "ERROR: album not found"
		end try
	end tell
end albumCount

on recentItems(n)
	set found to {}
	tell application "Photos"
		set allItems to every media item
		set total to count of allItems
		if n > total then set n to total
		repeat with i from (total - n + 1) to total
			set m to item i of allItems
			set mId to id of m
			try
				set mDate to (date of m) as string
			on error
				set mDate to ""
			end try
			try
				set mName to (name of m) as string
			on error
				set mName to ""
			end try
			set end of found to mId & tab & mDate & tab & mName
		end repeat
	end tell
	return joinLines(found)
end recentItems
