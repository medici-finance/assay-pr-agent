import base64
import http.server
import os
import socket
from pathlib import Path
import shutil
import ssl
import subprocess
import tempfile
import threading
import unittest
from unittest.mock import patch

import httpx

from cursor_pr import gitlab_tls, source, sync
from cursor_pr.config import project_from
from cursor_pr.credentials import forge_credentials


class GitLabTrustTests(unittest.TestCase):
    @unittest.skipUnless(shutil.which("haproxy"), "exercises the container TLS transport")
    def test_private_instance_with_current_then_revoked_certificate(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root/"index").touch()
            (root/"serial").write_text("0100")
            (root/"ca.conf").write_text("""[ca]
default_ca=issuer
[issuer]
database=index
new_certs_dir=.
certificate=gitlab-ca.pem
private_key=ca.key
serial=serial
default_md=sha256
default_days=10
default_crl_days=10
policy=policy
[policy]
commonName=supplied
[server]
subjectAltName=DNS:localhost
keyUsage=digitalSignature,keyEncipherment
extendedKeyUsage=serverAuth
authorityKeyIdentifier=keyid
""")

            def openssl(*args):
                subprocess.run(["openssl", *args], cwd=root, check=True, capture_output=True)

            openssl("req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "10", "-subj", "/CN=fixture",
                    "-addext", "basicConstraints=critical,CA:TRUE", "-addext", "keyUsage=critical,keyCertSign,cRLSign",
                    "-keyout", "ca.key", "-out", "gitlab-ca.pem")
            openssl("req", "-new", "-newkey", "rsa:2048", "-nodes", "-subj", "/CN=localhost",
                    "-keyout", "server.key", "-out", "server.csr")
            openssl("ca", "-batch", "-config", "ca.conf", "-extensions", "server", "-in", "server.csr", "-out", "server.crt")
            seen = []

            class Handler(http.server.BaseHTTPRequestHandler):
                def do_GET(self):
                    seen.append((self.headers["Host"], self.path))
                    self.send_response(200)
                    self.end_headers()

                def log_message(self, *args):
                    pass

            class DualStack(http.server.ThreadingHTTPServer):
                address_family = socket.AF_INET6

            with DualStack(("::", 0), Handler) as server:
                tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
                tls.load_cert_chain(root/"server.crt", root/"server.key")
                server.socket = tls.wrap_socket(server.socket, server_side=True)
                threading.Thread(target=server.serve_forever, daemon=True).start()
                host = f"localhost:{server.server_port}"
                site = "https://" + host + "/gitlab"
                try:
                    for revoked in (False, True):
                        if revoked:
                            openssl("ca", "-config", "ca.conf", "-revoke", "server.crt")
                        openssl("ca", "-config", "ca.conf", "-gencrl", "-out", "gitlab-crl.pem")
                        ctx = gitlab_tls.context(root)
                        if revoked:
                            with self.assertRaises(httpx.ConnectError):
                                httpx.get(site, verify=ctx)
                        else:
                            self.assertEqual(httpx.get(site, verify=ctx).status_code, 200)
                        with gitlab_tls.transport(site + "/api/v4", root) as env:
                            url = env["REVIEW_GITLAB_LOCAL_ORIGIN"] + "/gitlab"
                            local = ssl.create_default_context(cafile=env["REVIEW_GITLAB_LOCAL_CA"])
                            self.assertEqual((root/"listener.pem").stat().st_mode & 0o777, 0o600)
                            code = httpx.get(url, verify=local).status_code
                            self.assertEqual(code, 503 if revoked else 200)
                        # Exercise the actual binaries' TLS and URL routing. A fixture HTTP response
                        # intentionally contains no git objects or MR metadata.
                        row = dict(provider="gitlab", gitlab_base=site, url=site + "/org/project",
                                   managed=True, requester_ids=[11])
                        project = project_from(row)
                        env = {"HOME": str(root), "PATH": os.environ["PATH"], "REVIEW_OPERATOR": "owner:11",
                               "REVIEW_GITLAB_TOKEN": "test-only", "REVIEW_GITLAB_CA_FILE": str(root/"gitlab-ca.pem"),
                               "REVIEW_GITLAB_CRL_FILE": str(root/"gitlab-crl.pem")}
                        before = len(seen)
                        with patch.dict(os.environ, env, clear=True), forge_credentials({"gl": project}):
                            try:
                                source.run_forge("change", project, numbers=[1])
                            except source.ReviewError:
                                pass
                            paths = [path for _, path in seen[before:]]
                            if not revoked:
                                self.assertTrue(any("/gitlab/api/v4/projects/" in path for path in paths), paths)
                            try:
                                password = source.reviewer_token_file("gitlab", "org/project", root)
                                sync.sync_ref("gitlab", project.url, root / "checkout", "HEAD", 1, password, root)
                            except subprocess.CalledProcessError:
                                pass
                        if revoked:
                            self.assertEqual(len(seen), before)
                        else:
                            self.assertTrue(any("/gitlab/org/project.git/" in path for _, path in seen[before:]))
                    self.assertTrue(all(h == host for h, _ in seen))
                finally:
                    server.shutdown()


@unittest.skipUnless(shutil.which("openssl"), "generates fixture certificates with openssl")
class CertificateBundleTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        root = Path(cls.tmp.name)
        cls.pem, cls.der = {}, {}
        for name in ("root", "intermediate"):
            subprocess.run(["openssl", "req", "-x509", "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:P-256", "-nodes",
                            "-subj", f"/CN=Corp {name}", "-days", "1", "-out", str(root / f"{name}.pem"),
                            "-keyout", str(root / f"{name}.key")], check=True, capture_output=True)
            cls.pem[name] = (root / f"{name}.pem").read_text()
            cls.der[name] = ssl.PEM_cert_to_DER_cert(cls.pem[name])
        cls.key = (root / "root.key").read_text()
        cls.text = subprocess.run(["openssl", "x509", "-in", str(root / "root.pem"), "-noout", "-text"],
                                  check=True, capture_output=True, text=True).stdout

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    def stored(self, bundle):
        value = gitlab_tls.validate(gitlab_tls.CA, bundle)
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        ctx.load_verify_locations(cadata=value)
        return value, ctx.get_ca_certs(binary_form=True)

    def test_text_around_certificates_is_accepted_and_not_kept(self):
        bundle = ("# Issuer: CN=Corp root\n# Label: \"Corp root\"\n" + self.pem["root"] + "\n" + self.text
                  + self.pem["intermediate"] + "trailing note\n")
        ssl.create_default_context().load_verify_locations(cadata=bundle)  # what the consumers accept
        value, loaded = self.stored(bundle)
        self.assertEqual(loaded, [self.der["root"], self.der["intermediate"]])
        self.assertEqual(value, "\n".join(ssl.DER_cert_to_PEM_cert(self.der[n]).strip() for n in ("root", "intermediate")))
        self.assertNotIn("Issuer", value)
        self.assertNotIn("trailing", value)

    def test_spaces_inside_a_base64_line_are_accepted(self):
        lines = self.pem["root"].splitlines()
        lines[1] = lines[1][:10] + " \t" + lines[1][10:]
        self.assertEqual(self.stored("\n".join(lines))[1], [self.der["root"]])

    def test_blank_space_around_a_pasted_bundle_is_accepted(self):
        self.assertEqual(self.stored("\n  \t" + self.pem["root"] + "  \n\n")[1], [self.der["root"]])

    def test_crlf_line_endings_are_accepted(self):
        value, loaded = self.stored(self.pem["root"].replace("\n", "\r\n"))
        self.assertEqual(loaded, [self.der["root"]])
        self.assertNotIn("\r", value)

    def test_bundles_without_a_clean_certificate_are_refused(self):
        body = "".join(self.pem["root"].splitlines()[1:-1])
        garbage = "-----BEGIN CERTIFICATE-----\nQUJDREVGR0hJSktMTU5PUFFSU1RVVldYWVo=\n-----END CERTIFICATE-----"
        two_in_one = ("-----BEGIN CERTIFICATE-----\n"
                      + base64.b64encode(self.der["root"] + self.der["intermediate"]).decode()
                      + "\n-----END CERTIFICATE-----")
        def wrap(der):
            return "-----BEGIN CERTIFICATE-----\n" + base64.b64encode(der).decode() + "\n-----END CERTIFICATE-----"
        trailing_bytes = wrap(self.der["root"] + b"\0\0")
        for bundle in ("", "# only a comment\n", self.key, self.pem["root"] + self.key, self.key + self.pem["root"],
                       "-----BEGIN TRUSTED CERTIFICATE-----\n" + body + "\n-----END TRUSTED CERTIFICATE-----",
                       self.pem["root"] + "-----BEGIN CERTIFICATE-----\n" + body,
                       self.pem["root"] + "-----BEGIN CERTIFICATE-----\n" + body[:40] + "#\n-----END CERTIFICATE-----",
                       "-----BEGIN CERTIFICATE-----\n" + body[:-4] + "\n-----END CERTIFICATE-----",
                       garbage, self.pem["root"] + garbage, two_in_one, trailing_bytes,
                       wrap(self.der["root"] + b"\x30"), wrap(self.der["root"] + b"\x30\x82"),
                       "-----BEGIN CERTIFICATE-----\n \n-----END CERTIFICATE-----",
                       "# retired CA: -----BEGIN CERTIFICATE-----" + body + "-----END CERTIFICATE-----\n",
                       "# retired CA: -----BEGIN CERTIFICATE-----" + body + "-----END CERTIFICATE-----\n" + self.pem["root"],
                       "# Each certificate sits between -----BEGIN CERTIFICATE----- and -----END lines\n" + self.pem["root"],
                       self.pem["root"] + "".join("# " + line + "\n" for line in self.pem["intermediate"].splitlines()),
                       "-----BEGIN CERTIFICATE-----" + body + "-----END CERTIFICATE-----",
                       self.pem["root"].replace("-----\n", "----- trailing\n", 1),
                       self.pem["root"].replace("-----BEGIN", "x -----BEGIN"),
                       *("# retired CA:" + sep + "-----BEGIN CERTIFICATE-----" + sep + body + sep + "-----END CERTIFICATE-----\n"
                         + self.pem["root"] for sep in ("\u2028", "\x0c", "\x0b", "\x85", "\x1c")),
                       self.pem["root"].replace("\n", "\x0c\n", 2),
                       self.pem["root"] + "".join("   " + line + "\n" for line in self.pem["intermediate"].splitlines()),
                       self.pem["root"].replace("-----END", " -----END"),
                       self.pem["root"] + "-----END CERTIFICATE-----\n"):
            with self.subTest(bundle=bundle[:60]), self.assertRaisesRegex(ValueError, "Expected PEM CERTIFICATE data"):
                gitlab_tls.validate(gitlab_tls.CA, bundle)

    def test_crl_still_requires_only_pem_blocks(self):
        with self.assertRaisesRegex(ValueError, "Expected PEM X509 CRL data"):
            gitlab_tls.validate(gitlab_tls.CRL, "# note\n-----BEGIN X509 CRL-----\nQUJD\n-----END X509 CRL-----")
