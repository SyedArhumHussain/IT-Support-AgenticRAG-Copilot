# Loriva Assist IT Handbook

Version 3.2 · Owner: IT Service Management · Applies to all Loriva Assist employees, contractors and temporary staff.

## About Loriva Assist and the IT Team

Loriva Assist is a mid-sized retail company with about 3,000 employees across 42 stores, two distribution centres and the head office in Lahore and Karachi. Store staff, warehouse teams and head-office departments all rely on shared IT systems: the point-of-sale platform, the inventory system, Microsoft 365 email and Teams, and the HR self-service portal.

The IT team has four groups. The IT Service Desk is the first point of contact for every request and incident. Infrastructure & Networks runs the data centre, store networks, Wi-Fi and VPN. End-User Computing manages laptops, desktops, mobile phones and software deployment. Information Security sets security policy, monitors threats and investigates incidents.

Contact the IT Service Desk through the self-service portal at https://itsupport.lorivaassist.example, by email at servicedesk@lorivaassist.example, or by phone on extension 4357 (4-HELP). The Service Desk is staffed 07:00 to 22:00, seven days a week. Outside those hours, the phone line routes P1 incidents to the on-call engineer.

## VPN Access

Remote access to internal systems requires the Loriva Assist VPN, which uses the GlobalProtect client. The client is pre-installed on every company laptop. Personal devices may not connect to the VPN.

To connect, open GlobalProtect from the system tray, confirm the portal address is vpn.lorivaassist.example, and sign in with your Loriva Assist email address and password. You will then be asked to approve an MFA prompt in Microsoft Authenticator. Once connected, the icon shows a shield with a check mark.

VPN access is granted automatically to head-office staff and store managers. Other employees need their line manager to request access through the portal using the "Remote Access Request" form. Requests are normally approved within one business day.

The VPN disconnects after 12 hours of continuous use and after 60 minutes of inactivity. Reconnect when prompted. Do not use split-tunnelling tools, third-party VPNs or proxy software on company devices; these are blocked and their use is logged.

## Password Policy

Every Loriva Assist account must have a password of at least 14 characters. We recommend a passphrase of four or more unrelated words, for example "lantern orbit cactus melody". Passwords must not contain your name, your username or the word "Loriva".

Passwords expire every 180 days, and you will receive reminder emails 14, 7 and 1 day before expiry. You cannot reuse any of your last 10 passwords. Change your password at https://password.lorivaassist.example or by pressing Ctrl+Alt+Del on a company Windows laptop and choosing "Change a password".

Never share your password or MFA codes with anyone, including IT staff, your manager or a colleague. The IT Service Desk will never ask for your password or an MFA code, by phone, email, chat or in person. If someone asks, refuse and report it to the Service Desk as a security incident.

Do not write passwords on paper or store them in plain-text files, spreadsheets or browser notes. Use the company-approved password manager, Bitwarden Enterprise, which is available in the Company Portal.

## Multi-Factor Authentication (MFA)

MFA is mandatory for all Loriva Assist accounts. It protects email, the VPN, the HR portal and every cloud application that uses single sign-on. The approved method is the Microsoft Authenticator app with number matching. SMS codes are allowed only as a temporary backup method for up to 14 days.

To enrol, visit https://aka.ms/mfasetup from a company device, scan the QR code with Microsoft Authenticator and approve the test notification. Register a backup method at the same time.

If you get a new phone, move Authenticator before you reset the old one, or contact the Service Desk to reset your MFA registration. MFA resets require identity verification through a video call with your camera on, or in person at the IT desk with your staff ID card.

Only approve an MFA prompt that you started yourself. If you receive a prompt you did not expect, deny it, change your password immediately, and report it to the Service Desk. Repeated unexpected prompts are a sign that someone knows your password.

## Software Installation

Company laptops are managed devices. Standard users do not have local administrator rights. Approved software is available for self-service installation from the Company Portal app, which includes Microsoft 365, Zoom, Adobe Acrobat Reader, 7-Zip, Notepad++, Visual Studio Code, Bitwarden and Power BI Desktop.

Software that is not in the Company Portal must be requested through the IT portal using the "Software Request" form. Requests are reviewed by End-User Computing for licensing and by Information Security for risk. Typical turnaround is three to five business days. Free or open-source software still needs approval.

Do not install browser extensions that are not on the approved list, and do not download installers from file-sharing sites. Unapproved software found during compliance scans will be removed automatically, and repeated violations are reported to the employee's manager.

## Lost or Stolen Devices

Report a lost or stolen laptop, phone or tablet to the IT Service Desk immediately by calling extension 4357, or +92 42 3500 4357 from outside the company network. Do not wait to see if the device turns up. Early reports let IT lock and wipe the device before data is exposed.

The Service Desk will lock the device remotely, revoke its sign-in tokens, and reset your password. If the device held customer or payment data, Information Security will open an incident. For stolen devices, you must also file a police report within 48 hours and send the report number to the Service Desk.

All company laptops are encrypted with BitLocker, and company phones are enrolled in Intune with a mandatory PIN. A replacement laptop can usually be issued within two business days. Repeated losses may require manager approval before a replacement is issued.

## Email Security

Phishing is the most common way attackers try to get into Loriva Assist. Be suspicious of any email that creates urgency, asks you to sign in, requests payment changes, or comes from an unexpected sender. Emails from outside the company show an "EXTERNAL" banner at the top.

Never open unexpected attachments or click links that ask for your password. Check the real address by hovering over links before clicking. Requests to change supplier bank details must always be confirmed by phone using a number from our supplier records, never one in the email itself.

Report suspicious emails with the "Report Phish" button in Outlook. This sends the email to Information Security and removes it from your inbox. If you clicked a link or entered your password, report it to the Service Desk at once and change your password. Fast reports are never punished.

Auto-forwarding company email to personal accounts is blocked. Do not send customer data, payroll data or passwords by email. Use the "Encrypt" option in Outlook when you must send confidential information to an approved external party.

## Remote Work

Employees approved for hybrid or remote work must use a Loriva Assist laptop and connect through the VPN to reach internal systems. Microsoft 365 apps such as Outlook, Teams and OneDrive work without the VPN.

Work from a private space where screens cannot be overlooked, and lock your laptop with Windows+L whenever you step away. Do not let family members or friends use company devices. Avoid public Wi-Fi where possible; if you must use it, connect to the VPN before doing any work.

Store work files in OneDrive or SharePoint, not on the laptop desktop or USB drives. USB storage devices are blocked by default on company laptops. Printing company documents at home is allowed only for non-confidential material, and printed copies must be shredded.

## Wi-Fi

Loriva Assist offices and stores have three wireless networks. "Loriva-Corp" is for company devices only and connects automatically using a device certificate; no password is needed. "Loriva-Guest" is for visitors and personal devices; it gives internet access only and requires a daily code from reception. "Loriva-POS" is reserved for point-of-sale terminals and handheld scanners and must never be used by laptops or phones.

If your company laptop does not connect to Loriva-Corp, restart it while in the office so that it can renew its certificate. If it still fails, contact the Service Desk with the device's asset tag, which is the sticker on the underside of the laptop.

Never share the Loriva-Guest code outside the building, and never connect personal devices to Loriva-Corp or Loriva-POS. Do not set up personal hotspots or wireless routers in Loriva Assist locations.