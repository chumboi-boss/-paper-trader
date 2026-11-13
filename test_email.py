from mailer import send_email, build_code_email, email_is_configured

if not email_is_configured():
    print("Set the MAIL_ADDRESS and MAIL_APP_PASSWORD environment variables first.")
else:
    to = input("Send a test email to which address? ").strip()
    subject, text, html = build_code_email("123456", 15)
    status, detail = send_email(to, subject, text, html)
    print(status, "-", detail)