from email.message import EmailMessage

from sms_tool.providers import outlook_imap_client as outlook_imap


class TestOutlookImapTests:
    def test_plus_alias_uses_base_address_for_oauth_login(self):
        class Mailbox:
            email = "owner+oai01@outlook.com"

        assert outlook_imap.outlook_login_email(Mailbox()) == "owner@outlook.com"

    def test_html_message_is_normalized_to_graph_shape(self):
        msg = EmailMessage()
        msg["Subject"] = "Your temporary ChatGPT verification code"
        msg["To"] = "target@hotmail.com"
        msg["Date"] = "Sat, 04 Jul 2026 11:00:00 +0800"
        msg.set_content("<html><body>Your code is <b>123456</b></body></html>", subtype="html")

        shaped = outlook_imap.imap_message_to_graph_shape("Junk", b"42", msg.as_bytes())

        assert shaped["_source"] == "outlook_imap"
        assert shaped["_folder"] == "Junk"
        assert "123456" in shaped["body"]["content"]
        assert shaped["toRecipients"][0]["emailAddress"]["address"] == "target@hotmail.com"


if __name__ == "__main__":
    raise SystemExit(__import__("pytest").main([__file__, "-q"]))
