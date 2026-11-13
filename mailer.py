import os
import smtplib
from email.message import EmailMessage


MAIL_ADDRESS = os.environ.get("MAIL_ADDRESS", "")
MAIL_APP_PASSWORD = os.environ.get("MAIL_APP_PASSWORD", "")
SITE_NAME = "Paper Trader"


MAIL_SERVER = os.environ.get("MAIL_SERVER", "smtp.gmail.com")
MAIL_PORT = int(os.environ.get("MAIL_PORT", "587"))
# ==========================================================


def email_is_configured():
    return bool(MAIL_ADDRESS and MAIL_APP_PASSWORD)


def build_code_email(code, minutes):
    """Returns (subject, plain_text, html) for the verification email."""
    subject = f"{code} is your {SITE_NAME} verification code"

    text = (
        f"Your {SITE_NAME} verification code is: {code}\n\n"
        f"It expires in {minutes} minutes.\n"
        "If you did not create this account, you can ignore this email."
    )

    html = f"""
    <div style="font-family: Arial, sans-serif; background: #f4f8ff; padding: 24px;">
      <div style="max-width: 420px; margin: 0 auto; background: #ffffff;
                  border: 1px solid #dbe5f5; border-radius: 12px; overflow: hidden;">
        <div style="background: #1250c4; color: #ffffff; padding: 16px 24px;
                    font-size: 18px; font-weight: bold;">📈 {SITE_NAME}</div>
        <div style="padding: 24px; color: #0f1f3d;">
          <p style="margin-top: 0;">Use this code to verify your email address:</p>
          <div style="font-size: 34px; font-weight: bold; letter-spacing: 8px; text-align: center;
                      background: #e8f0fe; color: #1250c4; padding: 16px; border-radius: 8px;">{code}</div>
          <p style="color: #64748b; font-size: 14px;">
            This code expires in {minutes} minutes. If you did not create an account, ignore this email.
          </p>
        </div>
      </div>
    </div>
    """
    return subject, text, html


def send_email(to, subject, text_body, html_body=None):
    """Returns (status, detail). status is 'sent', 'not_configured' or 'failed'."""
    if not email_is_configured():
        return "not_configured", "Email is not set up yet."

    try:
        message = EmailMessage()
        message["Subject"] = subject
        message["From"] = f"{SITE_NAME} <{MAIL_ADDRESS}>"
        message["To"] = to
        message.set_content(text_body)
        if html_body:
            message.add_alternative(html_body, subtype="html")

        with smtplib.SMTP(MAIL_SERVER, MAIL_PORT, timeout=20) as server:
            server.starttls()
            server.login(MAIL_ADDRESS, MAIL_APP_PASSWORD.replace(" ", ""))
            server.send_message(message)

        return "sent", "Email sent."

    except smtplib.SMTPAuthenticationError:
        return "failed", "the email provider rejected the login (check the MAIL_ADDRESS and MAIL_APP_PASSWORD environment variables)"
    except Exception as error:
        print(f"Email error: {error}")
        return "failed", "the email could not be sent (see the Run panel for details)"