"""收信时先向邮箱服务器报一声自己是谁（IMAP 的 ID 命令，RFC 2971）。

为什么：网易（163、126）登录成功后没收到这一声就不让开收件箱，报“Unsafe Login”；Frappe 自带的收信不报（#4795）。
按服务器自己报出来的能力认，不按网址写死是哪几家；只报程序名，不带公司名、邮箱和内网地址。
"""

from frappe.email.receive import EmailServer


class IntroducedEmailServer(EmailServer):
    # 接在登录这一步上：断线重连、标已读时 Frappe 都会重登一次，每次登录后都得报。
    def connect_imap(self):
        connected = super().connect_imap()
        if "ID" in self.imap.capabilities:
            self.imap.xatom("ID", '("name" "ERPNext")')
        return connected


class EmailAccountMixin:
    def check_email_server_connection(self, email_server, in_receive):
        email_server.__class__ = IntroducedEmailServer
        return super().check_email_server_connection(email_server, in_receive)
