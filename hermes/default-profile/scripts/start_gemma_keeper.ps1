$su = New-CimInstance -ClassName Win32_ProcessStartup -ClientOnly -Property @{ShowWindow=[uint16]0}
$r = Invoke-CimMethod -ClassName Win32_Process -MethodName Create -Arguments @{CommandLine='"D:\Hermes\tools\python-3.14.9+20261021-win32-x64\python.exe" -I D:\Hermes\scripts\stocky_gemma_keeper.py'; CurrentDirectory='D:\Hermes'; ProcessStartupInformation=$su}
"$($r.ReturnValue) $($r.ProcessId)"
