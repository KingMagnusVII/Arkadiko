# Recipient-specific context injection

Put one UTF-8 .txt file here for each recipient Bridge profile.

Name each file exactly after the recipient's saved Bridge profile name, followed by .txt.

Starter files:
- Ordis.txt
- Magnus.txt
- Orchestrator.txt

When a ping arrives, the extension reads the recipient profile name from the inbox and asks the authenticated local Bridge API for the matching file. If the file exists and contains text, its contents are inserted before the automatically generated To: and From: headers.

Missing or empty files are normal and do not block delivery. These files apply only to incoming pings; OpenClaw task handoffs are sent unchanged.

After editing a file, no extension reload is needed. The API reads the file when a ping arrives. Restart the Bridge API only if you change API configuration, not when editing context text.

Do not put secrets in these files. Their contents are additional context, not permission to override system or safety rules.
