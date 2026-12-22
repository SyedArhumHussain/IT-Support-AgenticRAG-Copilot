# Loriva Assist IT Service Desk Runbook

Version 2.4 · Owner: IT Service Desk Lead · For Service Desk agents and for employees who want to try common fixes before raising a ticket.

## Email Troubleshooting

If Outlook will not send or receive email, first check the status bar at the bottom of Outlook. "Working Offline" means offline mode is on: open the Send/Receive tab and click "Work Offline" to turn it off. "Disconnected" usually means a network problem; check that other websites load.

Check the Microsoft 365 service status on the IT portal home page before troubleshooting further. If there is a known outage, do not raise a new ticket; follow the updates on the portal.

If only your mailbox is affected, try Outlook on the web at https://outlook.office.com. If it works there, the problem is the desktop app. Close Outlook, then start it in safe mode by holding Ctrl while opening it. If safe mode works, disable add-ins under File > Options > Add-ins. If Outlook still fails, repair Office from Settings > Apps > Microsoft 365 > Modify > Quick Repair.

A "mailbox full" warning means you have reached the 50 GB limit. Empty the Deleted Items folder and move old mail to your Online Archive. Emails stuck in the Outbox are often too large: the attachment limit is 25 MB, so share large files as OneDrive links instead.

## Slow Laptops

Most slow-laptop complaints are fixed by a full restart. Many users only close the lid, so the laptop can run for weeks without restarting. Use Start > Power > Restart, not Shut down, because Windows Fast Startup keeps the previous session.

Next, open Task Manager with Ctrl+Shift+Esc and sort by CPU and Memory. Close browsers with many tabs and apps you are not using. Check that at least 15% of the disk is free under Settings > System > Storage, and empty the Recycle Bin and Downloads folder if needed.

Check for pending updates in the Company Portal and in Windows Update. Updates installing in the background can slow the device for up to an hour. Laptops that are more than four years old may be due for a refresh; the Service Desk can check the device's purchase date from its asset tag.

If the laptop is still slow after these steps, raise a P3 ticket and include the asset tag, when the slowness started, and which apps are affected. Do not install "PC cleaner" or "speed booster" tools: they are not approved and are often malware.

## VPN Errors

"Gateway not responding" or "Unable to connect to portal": check that your internet connection works without the VPN, then confirm the portal address is vpn.lorivaassist.example. Hotel and airport networks sometimes block VPN traffic; try a mobile hotspot instead.

"Authentication failed": your password may have expired or your account may be locked. Sign in at https://password.lorivaassist.example to check. If you recently changed your password, restart the laptop while connected to the internet so the new password syncs.

"MFA timeout": the Authenticator prompt was not approved within 60 seconds. Open the Authenticator app before connecting so the notification arrives quickly, and check that your phone has a network connection.

"Not authorised for this gateway": your account does not have VPN access. Ask your line manager to submit a Remote Access Request. Service Desk agents must not grant VPN access without an approved request.

If the client connects but internal sites do not load, disconnect and reconnect, then run "ipconfig /flushdns" in Command Prompt. If the problem continues, raise a P3 ticket with a screenshot of the GlobalProtect status page.

## Printers

Head-office printers use Loriva Assist Secure Print. Send your job to the "Loriva-SecurePrint" queue, then tap your staff ID card on any printer to release it. Jobs that are not released are deleted after 24 hours.

If the Loriva-SecurePrint queue is missing, open the Company Portal and install the "Secure Print Client" package, then restart. If your card is not recognised, the card may need to be registered: tap it on the printer and follow the on-screen enrolment using your Loriva Assist username.

For paper jams, follow the diagram on the printer's screen and never use tools to remove paper. Toner and paper are replaced by Facilities, not IT; report low supplies to facilities@lorivaassist.example.

Store receipt printers are part of the point-of-sale system. If a store receipt printer fails, restart the POS terminal first. If several tills cannot print, raise a P2 ticket, because it affects trading.

## Account Lockouts

Accounts lock for 30 minutes after 8 failed sign-in attempts within 15 minutes. Wait 30 minutes or reset your password at https://password.lorivaassist.example using your registered MFA method.

Repeated lockouts are usually caused by an old password saved on another device, such as a phone mail app, a mapped drive or a saved Wi-Fi profile. Update or remove the saved password on every device after a password change.

Service Desk agents may unlock an account only after verifying the caller's identity with a video call, or with a call back to the phone number in the HR system. Agents must never ask for the user's password or an MFA code, and must never set a password on the user's behalf and read it out over the phone. Use a one-time temporary password sent to the user's registered mobile number.

Unexpected lockouts on accounts that belong to managers, finance staff or IT administrators must be reported to Information Security, because they can indicate a password-guessing attack.

## Ticket Priorities

Every ticket is assigned a priority from P1 to P4 based on impact and urgency. The Service Desk sets the priority, and may raise or lower it after triage.

- **P1 – Critical:** a company-wide or multi-store outage, a point-of-sale failure across a store, or an active security incident. Response within 15 minutes, resolution target 4 hours, worked 24/7.
- **P2 – High:** a single store or department cannot perform a key function, or a VIP is completely blocked. Response within 1 hour, resolution target 8 business hours.
- **P3 – Medium:** one user is affected and a workaround exists, such as a slow laptop or a printer problem. Response within 4 business hours, resolution target 3 business days.
- **P4 – Low:** service requests, how-to questions and minor issues, such as a software request. Response within 1 business day, resolution target 10 business days.

Business hours for P2 to P4 targets are 07:00 to 22:00, seven days a week. Response time means a Service Desk agent has acknowledged the ticket and contacted the user.

## Escalation

Tier 1 is the Service Desk, which resolves password, account, email and how-to issues. If a Tier 1 agent cannot resolve a ticket within 30 minutes of active work, or the issue needs administrator access, the agent escalates it to Tier 2.

Tier 2 is the resolver group that owns the system: End-User Computing for devices and software, Infrastructure & Networks for VPN, Wi-Fi and servers, and the Retail Systems team for point-of-sale. Tier 3 is the vendor or specialist engineering team, engaged by Tier 2.

Any suspected security incident, such as a lost device, a phishing click or suspicious sign-ins, is escalated straight to Information Security regardless of tier.

If a ticket misses its response or resolution target, the Service Desk Lead is alerted automatically. Employees who are unhappy with progress can ask the Service Desk to escalate to the Service Desk Lead, and then to the IT Service Management Manager. For P1 incidents, the duty manager sends status updates every 30 minutes until the incident is resolved.