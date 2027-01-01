# Dedicated smoke-test helper. Operate only this child PID's synthetic BTC ticket.
param(
  [Parameter(Mandatory)][int]$ExerciseProcess,
  [Parameter(Mandatory)][ValidatePattern('^[a-f0-9]{32}$')][string]$ReviewId,
  [Parameter(Mandatory)][ValidateSet('cancel','accept')][string]$Choice
)
$ErrorActionPreference='Stop'
Add-Type -AssemblyName UIAutomationClient
Add-Type -AssemblyName UIAutomationTypes
Add-Type -TypeDefinition @'
using System;
using System.Runtime.InteropServices;
public static class RehearsalTaskDialog {
  [DllImport("user32.dll")] private static extern uint GetWindowThreadProcessId(IntPtr window, out uint pid);
  [DllImport("user32.dll")] private static extern bool PostMessageW(IntPtr window, uint msg, IntPtr button, IntPtr value);
  public static bool Select(IntPtr window, uint pid, int button) {
    uint owner;
    // TDM_CLICK_BUTTON on this verified TaskDialog only. Never inject global input.
    return (button == 100 || button == 101) && GetWindowThreadProcessId(window, out owner) != 0 &&
           owner == pid && PostMessageW(window, 0x400 + 102, (IntPtr)button, IntPtr.Zero);
  }
}
'@
$process=Get-Process -Id $ExerciseProcess
if($process.Path -ne $env:CANDLESCOPE_QA_EXERCISE_BINARY -or $process.ProcessName -ne 'CandleScope'){throw 'Wrong rehearsal application'}
$condition=[System.Windows.Automation.PropertyCondition]::new([System.Windows.Automation.AutomationElement]::ProcessIdProperty,$ExerciseProcess)
$dialog=[System.Windows.Automation.PropertyCondition]::new([System.Windows.Automation.AutomationElement]::ClassNameProperty,'#32770')
$deadline=[DateTime]::UtcNow.AddSeconds(16)
$last='No native rehearsal dialog found'
while([DateTime]::UtcNow -lt $deadline){
  if($process.HasExited){throw 'Rehearsal application exited'}
  $roots=[System.Windows.Automation.AutomationElement]::RootElement.FindAll([System.Windows.Automation.TreeScope]::Children,$condition)
  $windows=@(foreach($root in $roots){
    $root
    $root.FindAll([System.Windows.Automation.TreeScope]::Children,$dialog)
  })
  $last='Waiting for the native prompt in the test process. ' + (($windows | ForEach-Object { $_.Current.ClassName + ' ' + $_.Current.Name }) -join ' | ')
  foreach($window in $windows){
    if($window.Current.ProcessId -ne $ExerciseProcess -or $window.Current.Name -notlike 'CandleScope*' -or $window.Current.ClassName -ne '#32770'){continue}
    $elements=$window.FindAll([System.Windows.Automation.TreeScope]::Descendants,[System.Windows.Automation.Condition]::TrueCondition)
    $content=($elements|ForEach-Object {$_.Current.Name}) -join ' '
    $last="Native dialog found, waiting for the exact local scenario, $($elements.Count) controls."
    if(-not ($content.Contains($ReviewId) -and $content.Contains('example.practice-ticket') -and $content.Contains('demo.exercise') -and $content.Contains('0.005 BTC') -and $content.Contains('60000 USDT') -and $content.Contains('300.3 USDT'))){continue}
    $zhConfirm=-join ([char[]](0x786e,0x8ba4,0x6f14,0x7ec3,0x6210,0x4ea4))
    $zhCancel=-join ([char[]](0x53d6,0x6d88))
    # The Windows TaskDialog provider can expose a CCPushButton as a Pane.
    $buttons=@($elements|Where-Object {
      $_.Current.ControlType.Id -eq [System.Windows.Automation.ControlType]::Button.Id -or
        ($_.Current.ControlType.Id -eq [System.Windows.Automation.ControlType]::Pane.Id -and $_.Current.ClassName -eq 'CCPushButton')
    })
    $yes=@($buttons|Where-Object {$_.Current.Name.Replace('&','') -in @('Confirm simulated fill',$zhConfirm)})
    $no=@($buttons|Where-Object {$_.Current.Name.Replace('&','') -in @('Cancel',$zhCancel)})
    if($yes.Count -ne 1 -or $no.Count -ne 1){throw 'Unrecognized confirmation buttons'}
    $button=if($Choice -eq 'accept'){$yes[0]}else{$no[0]}
    if($button.Current.ProcessId -ne $ExerciseProcess -or -not $button.Current.IsEnabled){throw 'Rehearsal target changed'}
    $invoke=$null
    if($button.TryGetCurrentPattern([System.Windows.Automation.InvokePattern]::Pattern,[ref]$invoke)){
      $invoke.Invoke()
    }elseif($button.Current.ClassName -eq 'CCPushButton' -and $button.Current.AutomationId -match '^CommandButton_(10[01])$'){
      if(-not [RehearsalTaskDialog]::Select([IntPtr]$window.Current.NativeWindowHandle,$ExerciseProcess,[int]$Matches[1])){
        throw 'Could not select the verified task button'
      }
    }else{
      throw 'No supported action on this task button'
    }
    Write-Output "Native rehearsal prompt matched $ReviewId $Choice"
    exit 0
  }
  Start-Sleep -Milliseconds 75
}
throw $last
