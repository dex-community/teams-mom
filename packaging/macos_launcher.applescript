property appTitle : "teams-mom - Verbali automatici"

on run
	try
		set bundlePath to POSIX path of ((path to me as text) & "Contents:Resources:teams_mom:teams_mom")
		set outDir to POSIX path of (path to home folder) & "teams-mom"
		do shell script "mkdir -p " & quoted form of outDir
		set logPath to quoted form of (outDir & "/app.log")
		set exePath to quoted form of bundlePath
		set outArg to quoted form of outDir

		set choice to button returned of (display dialog "Verbali Teams automatici" & return & return & "Scegli cosa fare:" buttons {"Annulla", "Controlla", "Apri interfaccia", "Avvia watch"} default button "Apri interfaccia")

		if choice is "Annulla" then return

		if choice is "Controlla" then
			set output to do shell script exePath & " check --outdir " & outArg & " 2>&1"
			display dialog output buttons {"OK"} default button "OK" with title appTitle
		else if choice is "Apri interfaccia" then
			do shell script "cd " & outArg & " && " & exePath & " >> " & logPath & " 2>&1 &"
			display dialog "Interfaccia grafica in avvio." & return & "Log: " & logPath buttons {"OK"} default button "OK" with title appTitle
		else
			do shell script "cd " & outArg & " && " & exePath & " watch --outdir " & outArg & " >> " & logPath & " 2>&1 &"
			display dialog "Watcher avviato in background (controllo ogni 5 minuti)." & return & "Log: " & logPath buttons {"OK"} default button "OK" with title appTitle
		end if
	on error errMsg
		display dialog "Errore: " & errMsg buttons {"OK"} default button "OK" with title appTitle
	end try
end run
