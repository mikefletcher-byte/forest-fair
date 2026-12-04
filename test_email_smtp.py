"""Tests for configurable SMTP delivery of Forest Fair sign-in email."""

import os
import unittest
from unittest.mock import patch

from email_smtp import send_email_code


class FakeSMTP:
    def __init__(self, *args, **kwargs):
        self.args = args
        self.kwargs = kwargs
        self.message = None
        self.logged_in = None
        self.started_tls = False

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return False

    def ehlo(self):
        return None

    def starttls(self, **kwargs):
        self.started_tls = True

    def login(self, username, password):
        self.logged_in = (username, password)

    def send_message(self, message):
        self.message = message


class EmailSmtpTests(unittest.TestCase):
    def test_sends_html_and_plain_text_using_starttls(self):
        fake = FakeSMTP()
        env = {
            "SMTP_HOST": "smtp.example.net",
            "SMTP_PORT": "587",
            "SMTP_USERNAME": "mailer@example.net",
            "SMTP_PASSWORD": "test-only-password",
            "SMTP_FROM_EMAIL": "mailer@example.net",
            "SMTP_SECURITY": "starttls",
        }
        with patch.dict(os.environ, env, clear=False), patch(
            "email_smtp.smtplib.SMTP", return_value=fake
        ):
            send_email_code("Person@Example.com", "123456")

        self.assertTrue(fake.started_tls)
        self.assertEqual(fake.logged_in, ("mailer@example.net", "test-only-password"))
        self.assertEqual(fake.message["To"], "person@example.com")
        self.assertIn("Forest Fair", fake.message["Subject"])
        self.assertEqual(fake.message.get_content_type(), "multipart/alternative")
        self.assertIn("123456", fake.message.get_body(preferencelist=("plain",)).get_content())
        self.assertIn("123456", fake.message.get_body(preferencelist=("html",)).get_content())


if __name__ == "__main__":
    unittest.main()
