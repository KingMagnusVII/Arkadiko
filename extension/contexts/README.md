# Recipient-specific Bridge context

Place one UTF-8 `.txt` file here for each recipient Bridge profile.

Name each file exactly after the recipient's saved Bridge profile name, followed by `.txt`.

Examples:
- `Main.txt`
- `Magnus.txt`
- `Research.txt`

When a ping is received, the extension looks for the file matching the ping's target profile. If it exists, its contents are inserted before the `To:` and `From:` routing headers. Missing files are simply skipped.

You can leave this folder empty until you need recipient-specific context. Keep shared context in `../BRIDGE_CONTEXT.md`.
