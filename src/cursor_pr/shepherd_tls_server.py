"""Serve independent project workers with bounded connection slots and request lifetimes."""
from http.server import HTTPServer
import socket
from socketserver import ThreadingMixIn
import threading


class Server(ThreadingMixIn, HTTPServer):
    daemon_threads = True
    connection_limit = 16
    request_seconds = 10

    def __init__(self, *args, **kwargs):
        self.slots = threading.BoundedSemaphore(self.connection_limit)
        super().__init__(*args, **kwargs)

    def process_request(self, request, client_address):
        if not self.slots.acquire(blocking=False):
            self.shutdown_request(request)
            return
        try:
            super().process_request(request, client_address)
        except BaseException:
            self.slots.release()
            raise

    def process_request_thread(self, request, client_address):
        try:
            super().process_request_thread(request, client_address)
        finally:
            self.slots.release()

    @staticmethod
    def expire(connection):
        try:
            connection.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass  # The request may have completed concurrently.

    def finish_request(self, request, client_address):
        # Negotiate TLS on the connection thread. The accept loop remains free.
        try:
            with self.context.wrap_socket(request, server_side=True, do_handshake_on_connect=False) as tls:
                deadline = threading.Timer(self.request_seconds, self.expire, (tls,))
                deadline.start()
                try:
                    tls.settimeout(5)
                    tls.do_handshake()
                    super().finish_request(tls, client_address)
                finally:
                    deadline.cancel()
        except OSError:
            pass  # Client disconnect or a connection that reached its deadline.
