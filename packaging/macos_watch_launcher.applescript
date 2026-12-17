on run
	try
		set bundlePath to POSIX path of ((path to me as text) & "Contents:Resources:teams_mom:teams_mom")
		set outDir to POSIX path of (path to home folder) & "teams-mom"
		do shell script "mkdir -p " & quoted form of outDir
		set logPath to quoted form of (outDir & "/app.log")
		do shell script "cd " & quoted form of outDir & " && " & quoted form of bundlePath & " watch --outdir " & quoted form of outDir & " >> " & logPath & " 2>&1 &"
	on error errMsg
		display dialog "Avvio watcher non riuscito: " & errMsg buttons {"OK"} default button "OK"
	end try
end run
