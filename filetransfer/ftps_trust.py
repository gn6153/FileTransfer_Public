"""Explicit FTPS trust for a single, independently approved leaf certificate."""
from datetime import datetime, timezone
from ftplib import FTP, FTP_TLS
from hashlib import sha256
from hmac import compare_digest
from pathlib import Path
import re
import ssl
from tempfile import TemporaryDirectory


class CertificateRejected(ssl.SSLCertVerificationError):
    pass


def fingerprint(text):
    value = re.sub(r"[:\s]", "", text).lower()
    if not re.fullmatch(r"[0-9a-f]{64}", value):
        raise ValueError("확인한 SHA-256 지문 64자리를 입력하세요.")
    return value


def certificate_details(der):
    if not der:
        raise CertificateRejected("서버에서 인증서를 받지 못했습니다.")
    # CPython's bundled OpenSSL decoder returns the same fields as getpeercert()
    # does for verified connections. This file contains only the public certificate.
    with TemporaryDirectory() as directory:
        path = Path(directory) / "server.pem"
        path.write_text(ssl.DER_cert_to_PEM_cert(der), encoding="ascii")
        details = ssl._ssl._test_decode_cert(str(path))
    return {**details, "fingerprint": sha256(der).hexdigest()}


def check_validity(details, now=None):
    now = datetime.now(timezone.utc).timestamp() if now is None else now
    if not ssl.cert_time_to_seconds(details["notBefore"]) <= now <= ssl.cert_time_to_seconds(details["notAfter"]):
        raise CertificateRejected("등록 인증서의 유효기간을 벗어났습니다. PC 날짜를 확인하고 담당자에게 갱신을 요청하세요.")


def verify_pin(socket, expected):
    der = socket.getpeercert(binary_form=True)
    if not der or not compare_digest(sha256(der).hexdigest(), expected):
        raise CertificateRejected("서버 인증서가 등록된 지문과 다릅니다. 담당자가 새 지문을 확인해 다시 등록하세요.")
    check_validity(certificate_details(der))


def tls_context(ca_file=None, *, inspect_or_pin=False):
    if inspect_or_pin:
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        context.check_hostname = False
        context.verify_mode = ssl.CERT_NONE
    else:
        context = ssl.create_default_context(cafile=ca_file)
    context.minimum_version = ssl.TLSVersion.TLSv1_2
    return context


class PinnedFTP(FTP_TLS):
    def __init__(self, pin, **kwargs):
        self.pin = fingerprint(pin)
        super().__init__(context=tls_context(inspect_or_pin=True), **kwargs)

    def auth(self):
        result = super().auth()
        try:
            verify_pin(self.sock, self.pin)
        except (OSError, ValueError):
            self.close()
            raise
        return result

    def ntransfercmd(self, cmd, rest=None):
        if not self._prot_p:
            raise CertificateRejected("암호화된 FTPS 데이터 연결이 필요합니다.")
        raw, size = FTP.ntransfercmd(self, cmd, rest)
        secured = None
        try:
            secured = self.context.wrap_socket(raw, server_hostname=self.host, session=self.sock.session)
            verify_pin(secured, self.pin)
        except BaseException:
            (secured if secured is not None else raw).close()
            raise
        return secured, size


def inspect_certificate(host, port):
    # This instance can only inspect the peer. No credentials are accepted here.
    with FTP_TLS(context=tls_context(inspect_or_pin=True), timeout=12) as ftp:
        ftp.connect(host, port)
        ftp.auth()
        return certificate_details(ftp.sock.getpeercert(binary_form=True))
