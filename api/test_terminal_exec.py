"""Regression tests for terminal command denylist validation."""
import tempfile, unittest
from pathlib import Path
from fastapi import HTTPException
from terminal_exec import validate_command, _build_cmd_command_line

class TerminalCommandValidationTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory(); self.workspace=Path(self.temp.name)
    def tearDown(self): self.temp.cleanup()
    def test_rejects_exact_requested_denylist(self):
        blocked=["mkfs","format","mount","umount","fdisk","dd","parted","diskpart","sudo","su","passwd","adduser","useradd","usermod","groupadd","chsh","visudo","shutdown","reboot","halt","poweroff","init","iptables","firewall","netsh","sfc","bcdedit","reg","net","sc","runas","cipher","takeown","Remove-Item","Clear-Content","Set-Content","icacls","diskmgmt.msc","net1","taskkill","Stop-Computer","Restart-Computer","Set-ExecutionPolicy"]
        for command in blocked:
            with self.subTest(command=command), self.assertRaises(HTTPException) as raised:
                validate_command(command,self.workspace)
            self.assertEqual(raised.exception.status_code,403)
    def test_denylist_is_case_insensitive(self):
        for command in ("REMOVE-ITEM","sEt-CoNtEnT","STOP-COMPUTER"):
            with self.subTest(command=command), self.assertRaises(HTTPException):
                validate_command(command,self.workspace)
    def test_allows_shell_operators_and_chaining(self):
        commands=('cd "C:\\Magnus\\Code\\Agents_Test" && git pull',"git status; whoami","python hello.py && whoami","git status | more","echo hello > output.txt","git status || echo failed")
        for command in commands:
            with self.subTest(command=command):
                self.assertEqual(validate_command(command,self.workspace),(command,None))
    def test_cmd_launch_preserves_quoted_path_and_shell_operators(self):
        command = 'cd "C:\\Magnus\\Code\\Agents_Test" && git pull'
        self.assertEqual(
            _build_cmd_command_line(r"C:\\Windows\\System32\\cmd.exe", command),
            '"C:\\Windows\\System32\\cmd.exe" /d /k cd "C:\\Magnus\\Code\\Agents_Test" && git pull',
        )

    def test_blocks_denylisted_commands_after_operators(self):
        for command in ("git status && shutdown","echo hello | Remove-Item file.txt","whoami; format"):
            with self.subTest(command=command), self.assertRaises(HTTPException):
                validate_command(command,self.workspace)

if __name__=="__main__": unittest.main()
