"""Parse launch wiring; execute only the URL helper with a process-launch stub."""

import base64
import shutil
import subprocess
from pathlib import Path

import pytest


ROOT = Path(__file__).resolve().parents[1]


def assert_launcher_ast(checks):
    powershell = shutil.which("powershell") or shutil.which("pwsh")
    if powershell is None:
        pytest.skip("PowerShell is needed for offline launcher AST tests")
    path = str(ROOT / "scripts" / "start.ps1").replace("'", "''")
    source = f"$LauncherPath = '{path}'\n" + r"""
$ErrorActionPreference = 'Stop'
Set-StrictMode -Version Latest
function Assert-That($Condition, [string]$Message) {
    if (-not $Condition) { throw $Message }
}
$Tokens = $null
$Errors = $null
$Ast = [System.Management.Automation.Language.Parser]::ParseFile($LauncherPath, [ref]$Tokens, [ref]$Errors)
Assert-That ($Errors.Count -eq 0) 'Launcher must parse without errors'
""" + checks
    encoded = base64.b64encode(source.encode("utf-16-le")).decode("ascii")
    result = subprocess.run([powershell, "-NoProfile", "-NonInteractive", "-EncodedCommand", encoded],
                            capture_output=True, text=True, timeout=20,
                            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    assert result.returncode == 0, result.stdout + result.stderr


def test_only_verified_reuse_and_success_branches_open_dashboard():
    assert_launcher_ast(r"""
$Branches = @($Ast.FindAll({ param($Node)
    $Node -is [System.Management.Automation.Language.IfStatementAst] -and
    $null -ne $Node.Clauses[0].Item1.Find({ param($Condition)
        $Condition -is [System.Management.Automation.Language.CommandAst] -and
        $Condition.GetCommandName() -eq 'Test-DailyCheckin'
    }, $true)
}, $true))
Assert-That ($Branches.Count -eq 2) 'Expected reuse and new-service verification branches'
foreach ($Branch in $Branches) {
    $Body = $Branch.Clauses[0].Item2
    $Open = @($Body.FindAll({ param($Node)
        $Node -is [System.Management.Automation.Language.CommandAst] -and
        $Node.GetCommandName() -eq 'Open-Dashboard'
    }, $true))
    Assert-That ($Open.Count -eq 1) 'Verified service must open the dashboard before returning'
    $Returns = @($Body.Statements | Where-Object { $_ -is [System.Management.Automation.Language.ReturnStatementAst] })
    Assert-That ($Returns.Count -eq 1) 'Verified branch must return after launch'
    Assert-That ($Open[0].Extent.EndOffset -lt $Returns[0].Extent.StartOffset) 'Dashboard call must precede return'
}
$AllOpens = @($Ast.FindAll({ param($Node)
    $Node -is [System.Management.Automation.Language.CommandAst] -and $Node.GetCommandName() -eq 'Open-Dashboard'
}, $true))
Assert-That ($AllOpens.Count -eq 2) 'Unverified or failing paths must not open any browser'
$Starts = @($Ast.FindAll({ param($Node)
    $Node -is [System.Management.Automation.Language.CommandAst] -and $Node.GetCommandName() -eq 'Start-Process'
}, $true))
Assert-That ($Starts.Count -eq 2) 'Only the background server and dashboard may be launched'
$Background = @($Starts | Where-Object { $_.Extent.Text -like '*-FilePath $PythonW *' })
Assert-That ($Background.Count -eq 1) 'Background launch must use the controlled PythonW path'
Assert-That ($Background[0].Extent.Text -like '*-WindowStyle Hidden*') 'PythonW must stay hidden'
""")


def test_dashboard_helper_opens_only_controlled_url_and_honors_no_browser():
    assert_launcher_ast(r"""
$NoBrowserParameter = @($Ast.ParamBlock.Parameters | Where-Object { $_.Name.VariablePath.UserPath -eq 'NoBrowser' })
Assert-That ($NoBrowserParameter.Count -eq 1) 'Noninteractive callers need an explicit NoBrowser switch'
Assert-That ($NoBrowserParameter[0].StaticType -eq [switch]) 'NoBrowser must be a switch'
$PortParameter = @($Ast.ParamBlock.Parameters | Where-Object { $_.Name.VariablePath.UserPath -eq 'Port' })
Assert-That ($PortParameter.Count -eq 1 -and $PortParameter[0].StaticType -eq [int]) 'Port must be an integer'
$BaseUrl = $Ast.Find({ param($Node)
    $Node -is [System.Management.Automation.Language.AssignmentStatementAst] -and $Node.Left.Extent.Text -eq '$BaseUrl'
}, $true)
Assert-That ($BaseUrl.Right.Extent.Text -eq '"http://127.0.0.1:$Port"') 'Browser target must be a controlled loopback URL'
$Helper = $Ast.Find({ param($Node)
    $Node -is [System.Management.Automation.Language.FunctionDefinitionAst] -and $Node.Name -eq 'Open-Dashboard'
}, $true)
Assert-That ($null -ne $Helper) 'Dashboard opening must be a small isolated helper'
$Commands = @($Helper.Body.FindAll({ param($Node)
    $Node -is [System.Management.Automation.Language.CommandAst]
}, $true))
Assert-That ($Commands.Count -eq 1 -and $Commands[0].GetCommandName() -eq 'Start-Process') 'Helper may only launch the dashboard'

# Never dot-source or execute the launcher. Run only the parsed leaf helper with
# Start-Process shadowed, so no browser, server, health probe or mutex is used.
$script:Opened = @()
function Start-Process([string]$FilePath, [string]$WindowStyle) {
    Assert-That ($WindowStyle -eq 'Normal') 'Only the explicitly requested browser should be visible'
    $script:Opened += $FilePath
}
$Leaf = $Helper.Body.GetScriptBlock()
$BaseUrl = 'http://127.0.0.1:18770'
$NoBrowser = $false
& $Leaf
Assert-That ($script:Opened.Count -eq 1 -and $script:Opened[0] -eq 'http://127.0.0.1:18770/') 'Open exactly the controlled dashboard'
$NoBrowser = $true
& $Leaf
Assert-That ($script:Opened.Count -eq 1) 'NoBrowser must suppress browser launch'
""")


def test_readme_discloses_browser_default_and_noninteractive_opt_out():
    readme = (ROOT / "README.md").read_text(encoding="utf-8-sig")
    assert "-NoBrowser" in readme
    assert "\u4e0d\u81ea\u52a8\u6253\u5f00\u7528\u6237\u6d4f\u89c8\u5668" not in readme
