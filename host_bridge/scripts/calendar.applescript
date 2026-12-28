-- Calendar operations for the host bridge (see host_bridge/command_policy.py).
-- Values arrive as arguments and are only ever used as data.
--
--   names
--   list    <calendar> <start> <end>
--   create  <title> <start> <end> <calendar or ""> <location or ""> <notes or "">
--   delete  <title> <day start> <day end> [calendars to skip ...]
--
-- Date format: 2026-04-20T14:00:00. Dates are built from numbers because
-- AppleScript's own date parsing depends on the Mac's language setting.

on run argv
	set operation to item 1 of argv
	if operation is "names" then
		return calendarNames()
	else if operation is "list" then
		return listEvents(item 2 of argv, dateFrom(item 3 of argv), dateFrom(item 4 of argv))
	else if operation is "create" then
		return createEvent(item 2 of argv, dateFrom(item 3 of argv), dateFrom(item 4 of argv), item 5 of argv, item 6 of argv, item 7 of argv)
	else if operation is "delete" then
		set skipNames to {}
		if (count of argv) > 4 then set skipNames to items 5 thru -1 of argv
		return deleteEvent(item 2 of argv, dateFrom(item 3 of argv), dateFrom(item 4 of argv), skipNames)
	end if
	error "unknown operation"
end run

on dateFrom(isoText)
	set d to current date
	set day of d to 1
	set year of d to (text 1 thru 4 of isoText) as integer
	set month of d to (text 6 thru 7 of isoText) as integer
	set day of d to (text 9 thru 10 of isoText) as integer
	set time of d to ((text 12 thru 13 of isoText) as integer) * hours + ((text 15 thru 16 of isoText) as integer) * minutes + ((text 18 thru 19 of isoText) as integer)
	return d
end dateFrom

on calendarNames()
	tell application "Calendar"
		set out to ""
		repeat with c in calendars
			set out to out & (name of c) & linefeed
		end repeat
		return out
	end tell
end calendarNames

on listEvents(calName, startDate, endDate)
	with timeout of 12 seconds
		tell application "Calendar"
			set out to ""
			try
				set cal to calendar calName
				set evts to (every event of cal whose start date ≥ startDate and start date ≤ endDate)
				repeat with evt in evts
					set evtStart to start date of evt
					set evtTitle to summary of evt
					set evtLoc to location of evt
					if evtLoc is missing value then set evtLoc to ""
					set out to out & (evtStart as string) & " | " & evtTitle
					if evtLoc is not "" then set out to out & " @ " & evtLoc
					set out to out & linefeed
				end repeat
			on error
				return ""
			end try
			return out
		end tell
	end timeout
end listEvents

on createEvent(evtTitle, startDate, endDate, calName, evtLoc, evtNotes)
	tell application "Calendar"
		if calName is "" then
			set cal to first calendar
		else
			set cal to calendar calName
		end if
		set evt to make new event at end of events of cal with properties {summary:evtTitle, start date:startDate, end date:endDate}
		if evtLoc is not "" then set location of evt to evtLoc
		if evtNotes is not "" then set description of evt to evtNotes
	end tell
	return "Event created: " & evtTitle & " at " & (startDate as string)
end createEvent

on deleteEvent(evtTitle, dayStart, dayEnd, skipNames)
	set deletedFrom to ""
	with timeout of 60 seconds
		tell application "Calendar"
			repeat with cal in calendars
				set calName to name of cal
				if skipNames does not contain calName then
					try
						with timeout of 10 seconds
							set matched to (every event of cal whose summary is evtTitle and start date ≥ dayStart and start date ≤ dayEnd)
							if (count of matched) > 0 then
								delete item 1 of matched
								set deletedFrom to calName
								exit repeat
							end if
						end timeout
					on error
						-- keep looking in the other calendars
					end try
				end if
			end repeat
		end tell
	end timeout
	if deletedFrom is "" then return "No event found: " & evtTitle & " on " & (dayStart as string)
	return "Deleted event: " & evtTitle & " on " & (dayStart as string) & " from [" & deletedFrom & "]"
end deleteEvent
