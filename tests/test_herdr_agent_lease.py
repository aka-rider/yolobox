"""nix/guest/herdr-agent-lease.sh under bash and socat, against a fake herdr socket.
herdr ends an SSH agent registration at the first byte written after its request.
"""

import json
import socket
import unittest
from subprocess import PIPE, Popen

from shell_harness import BASH, FACTS, REPO, ShellCase, needs_tool

SCRIPT = REPO / "nix" / "guest" / "herdr-agent-lease.sh"
AGENT_SOCK = FACTS["agent_auth_sock"]


def line(message):
    return (json.dumps(message, separators=(",", ":")) + "\n").encode()


@needs_tool("socat")
class HerdrAgentLease(ShellCase):
    def setUp(self):
        super().setUp()
        self.api_sock = str(self.tmp / "herdr.sock")
        self.env.update(HERDR_API_SOCK=self.api_sock, AGENT_AUTH_SOCK=AGENT_SOCK)

    def start_lease(self):
        """The script running, its connection to the fake herdr, and the file of
        the bytes it sends on that connection."""
        server = socket.socket(socket.AF_UNIX)
        self.addCleanup(server.close)
        server.settimeout(self.timeout)
        server.bind(self.api_sock)
        server.listen(1)
        proc = Popen(
            [*BASH, str(SCRIPT)], env=self.env, stdout=PIPE, stderr=PIPE, text=True
        )
        self.addCleanup(proc.wait)
        self.addCleanup(proc.kill)
        conn, _ = server.accept()
        self.addCleanup(conn.close)
        conn.settimeout(self.timeout)
        return proc, conn, conn.makefile("rb")

    def finish(self, proc):
        out, err = proc.communicate(timeout=self.timeout)
        self.assertNotEqual(proc.returncode, 0)
        self.assertEqual(out, "")
        return err

    def test_it_registers_the_agent_socket_then_waits_until_herdr_hangs_up(self):
        proc, conn, sent = self.start_lease()
        request = json.loads(sent.readline())
        self.assertEqual(request["params"], {"socket_path": AGENT_SOCK})
        conn.sendall(line({"id": request["id"], "result": {"type": "ok"}}))
        conn.shutdown(socket.SHUT_WR)
        self.assertEqual(sent.read(), b"")
        self.assertTrue(self.finish(proc))

    def test_it_exits_naming_the_reply_when_herdr_refuses_the_socket(self):
        proc, conn, sent = self.start_lease()
        sent.readline()
        conn.sendall(line({"id": "x", "error": {"code": "invalid_ssh_agent"}}))
        self.assertIn("invalid_ssh_agent", self.finish(proc))

    def test_it_exits_naming_the_api_socket_when_herdr_closes_before_replying(self):
        proc, conn, sent = self.start_lease()
        sent.readline()
        # Not close(): `sent` still holds the socket open.
        conn.shutdown(socket.SHUT_RDWR)
        self.assertIn(self.api_sock, self.finish(proc))

    def test_it_exits_naming_the_api_socket_when_herdr_is_not_listening(self):
        done = self.run_bash(SCRIPT)
        self.assertNotEqual(done.returncode, 0)
        self.assertIn(self.api_sock, done.stderr)


if __name__ == "__main__":
    unittest.main()
