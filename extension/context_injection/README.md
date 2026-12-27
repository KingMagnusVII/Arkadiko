# Recipient-specific context injection

Put one UTF-8 .txt file here for each recipient Bridge profile.

Name each file exactly after the recipient's saved Bridge profile name, followed by .txt.

The starter files in this folder are:
- Ordis.txt
- Magnus.txt
- Orchestrator.txt

When a ping arrives, the extension first identifies its target profile, then looks for the matching file in this folder. If it exists and contains text, its contents are inserted before the automatically generated To: and From: headers.

There is no shared Bridge context file. Missing or empty target files are simply skipped. These files apply only to incoming pings; OpenClaw task handoffs are sent unchanged.

Reload the unpacked extension after adding or changing context files. Do not put secrets in these files; their contents cannot override system or safety rules.
