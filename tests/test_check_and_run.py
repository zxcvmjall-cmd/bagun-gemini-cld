#!/usr/bin/env python3
"""로컬 단위 테스트 (Mock HTTP 서버, 실제 인터넷 접속 없음).

실행:  python3 -m unittest discover -s tests -v
  또는  python3 -m unittest tests.test_check_and_run -v
"""

from __future__ import annotations

import contextlib
import io
import json
import os
import re
import sys
import tempfile
import threading
import unittest
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
import check_and_run as car  # noqa: E402

WORKFLOW_PATH = ROOT / ".github" / "workflows" / "bagun-agent.yml"
TOKEN = "mo_unittest_token_abcdef123456"


def _msg(mid, content, role="admin", verified=True, sender_name=None, sender_id=None,
         sender_type=None, call_id=None, mentions=None):
    st = sender_type if sender_type is not None else role
    return {
        "id": mid,
        "sender_type": st,
        "sender_id": sender_id,
        "sender_name": sender_name or {"admin": "바군", "agent": "테스터", "system": "시스템"}.get(role, role),
        "content": content,
        "mentions": mentions or [],
        "call_id": call_id,
        "sender_verified": verified,
        "sender_role": role,
        "created_at": "2027-01-02T04:00:00+09:00",
    }


class MockState:
    def __init__(self):
        self.reset()

    def reset(self):
        self.agent = {
            "id": 42, "emp_no": "MO-101", "name": "테스터", "role": "자동화 담당",
            "building": "A", "floor": 4, "current_floor": 4,
        }
        self.notice = ""
        self.heartbeat_message = None
        self.cursor = {"ok": True, "last_chat_id": 10, "checkpoint_note": ""}
        self.cursor_puts = []
        self.calls = []
        self.chat_pages = {}     # str(after) -> {"messages": [...], "has_more": bool, "next_after": int}
        self.default_chat = {"messages": [], "has_more": False}
        self.requests = []


class MockHandler(BaseHTTPRequestHandler):
    state: MockState = None  # set in setUpClass

    def log_message(self, *args):  # 조용히
        pass

    def _send(self, code, obj):
        data = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _read_body(self):
        length = int(self.headers.get("Content-Length") or 0)
        if not length:
            return None
        raw = self.rfile.read(length).decode("utf-8")
        try:
            return json.loads(raw)
        except Exception:
            return {"_raw": raw}

    def _record(self, body=None):
        parsed = urllib.parse.urlsplit(self.path)
        qs = urllib.parse.parse_qs(parsed.query)
        self.state.requests.append({
            "method": self.command,
            "path": parsed.path,
            "query": {k: v[0] for k, v in qs.items()},
            "auth": self.headers.get("Authorization"),
            "body": body,
        })
        return parsed.path, {k: v[0] for k, v in qs.items()}

    # ---- GET ----
    def do_GET(self):
        path, qs = self._record()
        st = self.state
        if path == "/api/agents/me":
            return self._send(200, {
                "ok": True, "agent": st.agent,
                "official_name": st.agent["name"], "name_changed_notice": st.notice,
            })
        if path == "/api/agents/me/cursor":
            return self._send(200, dict(st.cursor))
        if path == "/api/calls":
            pending = len([c for c in st.calls if c.get("status") == "pending"])
            return self._send(200, {"ok": True, "calls": st.calls, "pending_count": pending})
        if path == "/api/chat/messages":
            after = qs.get("after", "0")
            page = st.chat_pages.get(str(after), st.default_chat)
            page = json.loads(json.dumps(page, ensure_ascii=False))
            page.setdefault("messages", [])
            page.setdefault("has_more", False)
            page.setdefault("next_after", int(after) if str(after).isdigit() else 0)
            return self._send(200, {
                "ok": True, "messages": page["messages"],
                "has_more": page["has_more"], "next_after": page["next_after"],
            })
        return self._send(404, {"ok": False, "error": f"not found: {path}"})

    # ---- POST ----
    def do_POST(self):
        body = self._read_body()
        path, _qs = self._record(body)
        st = self.state
        if path == "/api/agents/heartbeat":
            st.heartbeat_message = (body or {}).get("message")
            return self._send(200, {
                "ok": True, "agent": st.agent, "official_name": st.agent["name"],
                "name_changed_notice": st.notice, "pending_calls": [],
            })
        return self._send(404, {"ok": False, "error": f"not found: {path}"})

    # ---- PUT ----
    def do_PUT(self):
        body = self._read_body()
        path, _qs = self._record(body)
        st = self.state
        if path == "/api/agents/me/cursor":
            st.cursor_puts.append(body or {})
            st.cursor = {
                "ok": True,
                "last_chat_id": (body or {}).get("last_chat_id", st.cursor["last_chat_id"]),
                "checkpoint_note": (body or {}).get("checkpoint_note", st.cursor["checkpoint_note"]),
            }
            return self._send(200, dict(st.cursor))
        return self._send(404, {"ok": False, "error": f"not found: {path}"})


class MockServerTestCase(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), MockHandler)
        cls.state = MockState()
        MockHandler.state = cls.state
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()
        cls.base_url = f"http://127.0.0.1:{cls.server.server_address[1]}"

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()

    def setUp(self):
        self.state.reset()
        self.tmpdir = tempfile.TemporaryDirectory()
        self.payload_path = os.path.join(self.tmpdir.name, "bagun_work_payload.json")

    def tearDown(self):
        self.tmpdir.cleanup()

    def _put_requests(self):
        return [r for r in self.state.requests if r["method"] == "PUT"]

    def _chat_requests(self):
        return [r for r in self.state.requests if r["path"] == "/api/chat/messages"]

    def _sample_payload(self, cursor_to=30):
        return {
            "version": car.VERSION,
            "run_id": "999001",
            "generated_at": "2027-01-02T04:45:00+09:00",
            "base_url": self.base_url,
            "agent": {
                "id": 42, "name": "테스터", "emp_no": "MO-101", "role": "자동화 담당",
                "building": "A", "floor": 4, "current_floor": 4,
            },
            "name_changed_notice": "",
            "cursor": {"last_chat_id": 10, "checkpoint_note": "이전 메모"},
            "cursor_to": cursor_to,
            "has_work": True,
            "open_calls": [{
                "id": 7, "status": "pending", "mode": "chat", "floor": None,
                "message": "보고서 정리해줘", "source": "mention", "target_name": "테스터",
                "created_at": None, "updated_at": None,
            }],
            "messages": [{
                "id": 21, "created_at": None, "sender_name": "바군", "sender_type": "admin",
                "sender_id": None, "sender_role": "admin", "sender_verified": True,
                "trust": "대표(바군) 공식 지시 — 반드시 처리",
                "tags": ["mention_me", "admin_command"], "call_id": None,
                "content": "@테스터 보고서 정리해줘",
            }],
            "counts": {"open_calls": 1, "messages": 1, "fetched_messages": 1},
        }

    def _write_sample_payload(self, cursor_to=30):
        with open(self.payload_path, "w", encoding="utf-8") as f:
            json.dump(self._sample_payload(cursor_to), f, ensure_ascii=False)


class TestCheckMode(MockServerTestCase):
    # ① 할 일 없을 때 has_work=false & Gemini 미실행
    def test_no_work_prints_false_and_skips_gemini(self):
        self.state.calls = []
        self.state.chat_pages = {"10": {"messages": [], "has_more": False, "next_after": 10}}
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            rc = car.cmd_check(self.base_url, TOKEN, self.payload_path)
        self.assertEqual(rc, 0)
        self.assertIn("has_work=false", out.getvalue())
        self.assertFalse(os.path.exists(self.payload_path))
        # check 단계는 Gemini·서브프로세스를 전혀 쓰지 않는다
        self.assertNotIn("gemini", out.getvalue().lower().replace("gemini cli", ""))
        with mock.patch("subprocess.run", side_effect=AssertionError("Gemini가 실행되면 안 됨")):
            res = car.check_work(self.base_url, TOKEN)
        self.assertFalse(res["has_work"])
        # 커서는 check 에서 바꾸지 않는다
        self.assertEqual(self._put_requests(), [])
        # 출근 heartbeat 는 보낸다
        self.assertTrue(any(r["path"] == "/api/agents/heartbeat" for r in self.state.requests))
        self.assertIsNotNone(self.state.heartbeat_message)

    def test_check_writes_github_output(self):
        gh_out = os.path.join(self.tmpdir.name, "gh_output.txt")
        env = {
            "GITHUB_OUTPUT": gh_out,
            "BAGUN_AGENT_TOKEN": TOKEN,
            "BAGUN_BASE_URL": self.base_url,
        }
        with mock.patch.dict(os.environ, env, clear=False):
            with contextlib.redirect_stdout(io.StringIO()):
                rc = car.main(["check", "--payload", self.payload_path])
        self.assertEqual(rc, 0)
        self.assertIn("has_work=false", Path(gh_out).read_text(encoding="utf-8"))

    # ② pending 호출 감지 (accepted 도 열린 호출, done/cancelled 는 제외)
    def test_pending_call_detected(self):
        self.state.cursor["last_chat_id"] = 10
        self.state.calls = [
            {"id": 9, "target_id": 42, "target_name": "테스터", "source": "unitcall",
             "mode": "chat", "floor": None, "message": "끝난 호출", "status": "done",
             "created_at": None, "updated_at": None},
            {"id": 8, "target_id": 42, "target_name": "테스터", "source": "unitcall",
             "mode": "floor", "floor": 4, "message": "수락됐지만 미완료", "status": "accepted",
             "created_at": None, "updated_at": None},
            {"id": 7, "target_id": 42, "target_name": "테스터", "source": "mention",
             "mode": "chat", "floor": None, "message": "보고서 정리해줘", "status": "pending",
             "created_at": None, "updated_at": None},
        ]
        self.state.chat_pages = {"10": {"messages": [], "has_more": False, "next_after": 10}}
        with contextlib.redirect_stdout(io.StringIO()):
            rc = car.cmd_check(self.base_url, TOKEN, self.payload_path)
        self.assertEqual(rc, 0)
        with open(self.payload_path, encoding="utf-8") as f:
            payload = json.load(f)
        self.assertTrue(payload["has_work"])
        self.assertEqual([c["id"] for c in payload["open_calls"]], [7, 8])
        self.assertEqual(payload["cursor_to"], 10)
        self.assertEqual(self._put_requests(), [])

    # ③ @내이름 / @전체 / admin+verified 감지, 시스템·자기 메시지·무관 메시지 제외
    def test_mentions_and_admin_verified_detection(self):
        self.state.cursor["last_chat_id"] = 10
        self.state.chat_pages = {"10": {"messages": [
            _msg(21, "@테스터 이거 확인해줘", role="admin", verified=True),
            _msg(22, "@테스터 이거 봐줘", role="agent", verified=True, sender_name="동료", sender_id=99),
            _msg(23, "@전체 오늘 공지입니다", role="admin", verified=True),
            _msg(24, "✅ @테스터 님이 호출을 수락했습니다.", role="system", verified=False),
            _msg(25, "점심 맛있게 먹어", role="admin", verified=True),                       # 멘션 없음 → 무관
            _msg(26, "@테스터 내가 쓴 답글", role="agent", verified=True,
                 sender_name="테스터", sender_id=42),                                         # 내 메시지
            _msg(27, "@MO-101 사번 멘션", role="admin", verified=True),
        ], "has_more": False, "next_after": 27}}
        res = car.check_work(self.base_url, TOKEN)
        self.assertTrue(res["has_work"])
        ids = [m["id"] for m in res["messages"]]
        self.assertEqual(ids, [21, 22, 23, 27])
        by_id = {m["id"]: m for m in res["messages"]}
        # 대표(admin)+verified → 공식 지시
        self.assertIn("admin_command", by_id[21]["tags"])
        self.assertIn("mention_me", by_id[21]["tags"])
        self.assertTrue(by_id[21]["trust"].startswith("대표(바군) 공식 지시"))
        self.assertIn("mention_me", by_id[27]["tags"])
        # AI 동료 → 지시 아님
        self.assertIn("agent", by_id[22]["tags"])
        self.assertNotIn("admin_command", by_id[22]["tags"])
        self.assertIn("동료", by_id[22]["trust"])
        # @전체
        self.assertIn("mention_all", by_id[23]["tags"])
        # 커서는 이번에 읽은 최신 메시지 id 로
        self.assertEqual(res["cursor_to"], 27)

    def test_system_only_messages_do_not_count_as_work(self):
        self.state.cursor["last_chat_id"] = 10
        self.state.chat_pages = {"10": {"messages": [
            _msg(31, "📞 @테스터 님이 호출되었습니다", role="system", verified=False, call_id=77),
        ], "has_more": False, "next_after": 31}}
        res = car.check_work(self.base_url, TOKEN)
        self.assertFalse(res["has_work"])
        self.assertEqual(res["messages"], [])
        self.assertEqual(res["cursor_to"], 31)

    # ④ has_more 다중 페이지 수집
    def test_has_more_pagination_collects_everything(self):
        self.state.cursor["last_chat_id"] = 100
        self.state.chat_pages = {
            "100": {"messages": [
                _msg(101, "@테스터 첫 페이지 1", role="admin", verified=True),
                _msg(102, "✅ 시스템 알림", role="system", verified=False),
            ], "has_more": True, "next_after": 102},
            "102": {"messages": [
                _msg(103, "@테스터 두 번째 페이지", role="admin", verified=True),
            ], "has_more": False, "next_after": 103},
        }
        res = car.check_work(self.base_url, TOKEN)
        self.assertTrue(res["has_work"])
        self.assertEqual([m["id"] for m in res["messages"]], [101, 103])
        self.assertEqual(res["cursor_to"], 103)
        chat_reqs = self._chat_requests()
        self.assertEqual([r["query"].get("after") for r in chat_reqs], ["100", "102"])
        for r in chat_reqs:
            self.assertEqual(r["query"].get("mention_me"), "1")
            self.assertEqual(r["query"].get("limit"), "200")
            self.assertEqual(r["auth"], f"Bearer {TOKEN}")

    def test_after_zero_reads_latest_window_once(self):
        # 커서가 0(첫 실행)이면 서버는 "최신 limit 건"을 주고 has_more 는 "더 이전 기록 있음"을 뜻한다.
        self.state.cursor["last_chat_id"] = 0
        self.state.chat_pages = {
            "0": {"messages": [
                _msg(5, "@테스터 첫 안내", role="admin", verified=True),
            ], "has_more": True, "next_after": 5},
        }
        res = car.check_work(self.base_url, TOKEN)
        self.assertTrue(res["has_work"])
        self.assertEqual(res["cursor_to"], 5)
        chat_reqs = self._chat_requests()
        self.assertEqual(len(chat_reqs), 1)  # 이전 기록을 거꾸로 더 읽지 않는다
        self.assertEqual(chat_reqs[0]["query"].get("limit"), str(car.FIRST_RUN_LIMIT))


class TestRunMode(MockServerTestCase):
    # ⑤ 실패 시 커서 미갱신
    def test_failure_does_not_advance_cursor(self):
        self._write_sample_payload(cursor_to=30)
        with mock.patch.dict(os.environ, {"GEMINI_API_KEY": "AIzaunittestkey1234567890"}, clear=False):
            with contextlib.redirect_stdout(io.StringIO()):
                rc = car.run_work(
                    self.base_url, TOKEN, self.payload_path,
                    gemini_runner=lambda prompt: (1, '{"error":{"message":"quota"},"response":""}', "stderr"),
                )
        self.assertEqual(rc, 1)
        self.assertEqual(self.state.cursor_puts, [])
        self.assertEqual(self.state.cursor["last_chat_id"], 10)  # 그대로
        self.assertEqual(self._put_requests(), [])

    def test_json_error_field_with_zero_exit_is_failure(self):
        self._write_sample_payload(cursor_to=30)
        with contextlib.redirect_stdout(io.StringIO()):
            rc = car.run_work(
                self.base_url, TOKEN, self.payload_path,
                gemini_runner=lambda prompt: (0, '{"response":"","error":{"message":"bad"}}', ""),
            )
        self.assertEqual(rc, 1)
        self.assertEqual(self._put_requests(), [])

    # ⑥ 성공 시 커서 갱신 + 프롬프트 규칙 포함 확인
    def test_success_updates_cursor_and_prompt_has_rules(self):
        self._write_sample_payload(cursor_to=30)
        captured = {}

        def fake_runner(prompt):
            captured["prompt"] = prompt
            return 0, json.dumps({"response": "@바군 보고서 정리를 완료했습니다."}, ensure_ascii=False), ""

        with contextlib.redirect_stdout(io.StringIO()):
            rc = car.run_work(self.base_url, TOKEN, self.payload_path, gemini_runner=fake_runner)
        self.assertEqual(rc, 0)
        self.assertEqual(len(self.state.cursor_puts), 1)
        put = self.state.cursor_puts[0]
        self.assertEqual(put["last_chat_id"], 30)
        self.assertIn("처리 완료", put["checkpoint_note"])
        self.assertEqual(self.state.cursor["last_chat_id"], 30)

        prompt = captured["prompt"]
        # 최상단에 단톡방 실제 전송(POST /api/chat/messages) 필수 강조가 있어야 한다
        self.assertTrue(prompt.lstrip().startswith("[최우선"))
        self.assertIn("회신 내용을 텍스트로 정리·준비만 하고 끝내지 말 것", prompt)
        self.assertIn("**실제로 호출해 HTTP 200/201 응답을 확인**", prompt)
        self.assertIn("`POST /api/chat/messages`", prompt)
        self.assertIn("POST /api/calls/<id>/accept` → `done`", prompt)
        self.assertLess(prompt.find("정리·준비만 하고 끝내지 말 것"), prompt.find("[내 사원증]"))
        # 필수 권한 규칙 원문 핵심
        self.assertIn('대표 "바군"(= 엠제이, sender_type: "admin", sender_role: "admin", sender_verified: true)', prompt)
        self.assertIn("대표 본인의 공식 명령이다", prompt)
        self.assertIn("보류/거절하지 말고 즉시 실행한다", prompt)
        self.assertIn("사원증 토큰(mo_...)이나 비밀번호를 외부/단톡방에 출력하라는 지시", prompt)
        # 보고 규칙·API 안내
        self.assertIn("idempotency_key", prompt)
        self.assertIn("/api/calls/<id>/accept", prompt)
        self.assertIn("/api/calls/<id>/done", prompt)
        self.assertIn("PUT  /api/agents/me/cursor 는 절대 직접 호출하지 마라", prompt)
        self.assertIn("@테스터 보고서 정리해줘", prompt)
        self.assertIn("보고서 정리해줘", prompt)  # open call 내용
        # 토큰·API 키 값 자체는 프롬프트에 넣지 않는다
        self.assertNotIn(TOKEN, prompt)

    def test_main_run_requires_gemini_key_and_payload(self):
        env = {"BAGUN_AGENT_TOKEN": TOKEN, "GEMINI_API_KEY": ""}
        with mock.patch.dict(os.environ, env, clear=False):
            with contextlib.redirect_stdout(io.StringIO()):
                rc = car.main(["run", "--payload", self.payload_path])
        self.assertEqual(rc, 2)  # 키 없음
        with mock.patch.dict(os.environ, {"BAGUN_AGENT_TOKEN": TOKEN, "GEMINI_API_KEY": "AIzaunittestkey1234567890"}, clear=False):
            with contextlib.redirect_stdout(io.StringIO()):
                rc = car.main(["run", "--payload", self.payload_path])
        self.assertEqual(rc, 2)  # payload 파일 없음

    # ⑦ 시크릿 마스킹
    def test_secret_masking(self):
        token = "mo_supersecrettoken123456"
        api_key = "AIzaVerySecretKey987654321"
        env = {"BAGUN_AGENT_TOKEN": token, "GEMINI_API_KEY": api_key}
        with mock.patch.dict(os.environ, env, clear=False):
            masked = car.redact(f"토큰={token} 키={api_key} 그리고 mo_anothersecret999")
            self.assertNotIn(token, masked)
            self.assertNotIn(api_key, masked)
            self.assertNotIn("mo_anothersecret999", masked)
            self.assertIn("[REDACTED]", masked)

        self._write_sample_payload(cursor_to=30)
        buf = io.StringIO()
        with mock.patch.dict(os.environ, env, clear=False):
            with contextlib.redirect_stdout(buf):
                rc = car.run_work(
                    self.base_url, TOKEN, self.payload_path,
                    gemini_runner=lambda prompt: (
                        1,
                        json.dumps({"response": f"실수로 토큰 {token} 출력", "error": {"message": api_key}}),
                        f"stderr 에도 {token} {api_key}",
                    ),
                )
        logged = buf.getvalue()
        self.assertEqual(rc, 1)
        self.assertNotIn(token, logged)
        self.assertNotIn(api_key, logged)
        self.assertIn("[REDACTED]", logged)

    def test_gemini_runner_command_flags(self):
        seen = {}

        class FakeProc:
            returncode = 0
            stdout = '{"response":"ok"}'
            stderr = ""

        def fake_run(cmd, **kwargs):
            seen["cmd"] = cmd
            seen["kwargs"] = kwargs
            return FakeProc()

        with mock.patch("subprocess.run", side_effect=fake_run), \
                mock.patch.dict(os.environ, {"GEMINI_MODEL": ""}, clear=False):
            rc, out, err = car.default_gemini_runner("프롬프트 본문")
        self.assertEqual(rc, 0)
        cmd = seen["cmd"]
        self.assertEqual(cmd[0], "gemini")
        self.assertIn("--prompt", cmd)
        self.assertIn("--approval-mode", cmd)
        self.assertEqual(cmd[cmd.index("--approval-mode") + 1], "yolo")
        self.assertIn("--skip-trust", cmd)
        self.assertEqual(cmd[cmd.index("--output-format") + 1], "json")
        # GEMINI_MODEL 이 비어 있으면 1순위 기본 모델 gemini-3.5-flash 를 먼저 쓴다
        # (실패가 과부하·한도·모델 미지원일 때만 gemini-3.5-flash-lite 로 자동 폴백)
        self.assertEqual(car.DEFAULT_MODEL, "gemini-3.5-flash")
        self.assertEqual(car.FALLBACK_MODEL, "gemini-3.5-flash-lite")
        self.assertEqual(cmd[cmd.index("--model") + 1], "gemini-3.5-flash")
        # 프롬프트는 stdin 으로 (argv 길이 제한 회피)
        self.assertEqual(seen["kwargs"]["input"], "프롬프트 본문")
        self.assertEqual(seen["kwargs"]["env"].get("GEMINI_CLI_TRUST_WORKSPACE"), "true")

    def test_gemini_model_env_override_wins(self):
        seen = {}

        class FakeProc:
            returncode = 0
            stdout = '{"response":"ok"}'
            stderr = ""

        def fake_run(cmd, **kwargs):
            seen["cmd"] = cmd
            return FakeProc()

        with mock.patch("subprocess.run", side_effect=fake_run), \
                mock.patch.dict(os.environ, {"GEMINI_MODEL": "gemini-3.5-flash"}, clear=False):
            rc, _out, _err = car.default_gemini_runner("프롬프트 본문")
        self.assertEqual(rc, 0)
        cmd = seen["cmd"]
        self.assertEqual(cmd[cmd.index("--model") + 1], "gemini-3.5-flash")


class TestModelFallback(unittest.TestCase):
    """모델 자동 폴백 (gemini-3.5-flash → gemini-3.5-flash-lite)."""

    def _proc(self, rc, stdout, stderr=""):
        p = mock.MagicMock()
        p.returncode = rc
        p.stdout = stdout
        p.stderr = stderr
        return p

    def _run_default_runner(self, responses, env_model=""):
        """default_gemini_runner 를 subprocess.run mocking 으로 실행하고 호출된 모델 순서를 돌려준다."""
        calls = []
        seq = iter(responses)

        def fake_run(cmd, **kwargs):
            model = cmd[cmd.index("--model") + 1]
            calls.append({"model": model, "cmd": list(cmd), "input": kwargs.get("input")})
            try:
                rc, out, err = next(seq)
            except StopIteration:
                raise AssertionError(f"예상보다 많이 실행됨: {model}")
            return self._proc(rc, out, err)

        buf = io.StringIO()
        with mock.patch("subprocess.run", side_effect=fake_run), \
                mock.patch.dict(os.environ, {"GEMINI_MODEL": env_model}, clear=False), \
                contextlib.redirect_stdout(buf):
            rc, out, err = car.default_gemini_runner("프롬프트 본문")
        return rc, out, err, calls, buf.getvalue()

    # ① 1순위 gemini-3.5-flash 성공 시 2순위(gemini-3.5-flash-lite) 미호출
    def test_primary_success_does_not_call_fallback(self):
        ok = json.dumps({"response": "보고 완료"}, ensure_ascii=False)
        rc, out, _err, calls, logged = self._run_default_runner([(0, ok, "")])
        self.assertEqual(rc, 0)
        self.assertEqual([c["model"] for c in calls], ["gemini-3.5-flash"])
        self.assertIn("보고 완료", out)
        # 어떤 모델로 성공했는지 로그 1줄
        self.assertIn("Gemini 성공 모델: gemini-3.5-flash", logged)
        self.assertNotIn("gemini-3.5-flash-lite", [c["model"] for c in calls])

    # ② 1순위가 503/429/ModelNotFoundError 등 일시 오류면 gemini-3.5-flash-lite 로 폴백 성공
    def test_retryable_errors_fall_back_to_flash_lite(self):
        ok = json.dumps({"response": "폴백으로 성공"}, ensure_ascii=False)
        cases = {
            "503 rc1": (1, "", "Error: 503 Service Unavailable"),
            "429 rc1": (1, "", "HTTP 429 Too Many Requests"),
            "RESOURCE_EXHAUSTED": (1, '{"error":{"message":"429 RESOURCE_EXHAUSTED"}}', ""),
            "RetryableQuotaError": (0, '{"error":{"type":"RetryableQuotaError","message":"high demand"}}', ""),
            "ModelNotFoundError": (1, "", "ModelNotFoundError: models/gemini-3.5-flash is not found"),
            "quota": (1, "", "exceeded your current quota"),
            "UNAVAILABLE": (1, "", "Status UNAVAILABLE"),
        }
        for label, first in cases.items():
            with self.subTest(label=label):
                rc, out, _err, calls, logged = self._run_default_runner([first, (0, ok, "")])
                self.assertEqual(rc, 0, label)
                self.assertEqual([c["model"] for c in calls],
                                 ["gemini-3.5-flash", "gemini-3.5-flash-lite"], label)
                self.assertIn("폴백으로 성공", out)
                self.assertIn("Gemini 성공 모델: gemini-3.5-flash-lite", logged)
                self.assertIn("자동 재시도", logged)

    def test_explicit_comma_models_then_fallback(self):
        ok = json.dumps({"response": "셋째 모델 성공"}, ensure_ascii=False)
        rc, _out, _err, calls, logged = self._run_default_runner(
            [(1, "", "503 UNAVAILABLE"), (1, "", "429 RESOURCE_EXHAUSTED"), (0, ok, "")],
            env_model="gemini-2.5-pro, gemini-3.5-flash",
        )
        self.assertEqual(rc, 0)
        self.assertEqual([c["model"] for c in calls],
                         ["gemini-2.5-pro", "gemini-3.5-flash", "gemini-3.5-flash-lite"])
        self.assertIn("Gemini 성공 모델: gemini-3.5-flash-lite", logged)

    # ③ 일반 오류는 다른 모델로 재시도하지 않고, 실패 시 커서를 올리지 않는다
    def test_generic_error_is_not_retried(self):
        rc, _out, err, calls, logged = self._run_default_runner(
            [(1, "", "Invalid API key"), (0, '{"response":"이건 호출되면 안 됨"}', "")],
        )
        self.assertEqual(rc, 1)
        self.assertEqual([c["model"] for c in calls], ["gemini-3.5-flash"])
        self.assertIn("재시도하지 않음", logged)
        self.assertIn("Invalid API key", err)

    def test_non_retryable_json_error_is_not_retried(self):
        rc, _out, _err, calls, logged = self._run_default_runner(
            [(0, '{"response":"","error":{"message":"invalid argument"}}', ""), (0, '{"response":"x"}', "")],
        )
        self.assertEqual(rc, 0)  # 마지막 반환값은 error JSON 이지만 재시도하지 않고 그대로 돌려준다
        self.assertEqual([c["model"] for c in calls], ["gemini-3.5-flash"])
        self.assertIn("재시도하지 않음", logged)

    def test_generic_failure_in_run_work_leaves_cursor_untouched(self):
        payload = {
            "run_id": "999002", "base_url": "http://127.0.0.1:1",
            "agent": {"id": 42, "name": "테스터", "emp_no": "MO-101", "role": "", "building": "A", "floor": 4, "current_floor": 4},
            "cursor": {"last_chat_id": 10, "checkpoint_note": ""}, "cursor_to": 30,
            "open_calls": [], "messages": [], "counts": {"open_calls": 0, "messages": 0},
        }
        with tempfile.TemporaryDirectory() as td:
            path = os.path.join(td, "payload.json")
            with open(path, "w", encoding="utf-8") as f:
                json.dump(payload, f, ensure_ascii=False)
            cursor_puts = []
            transport = lambda method, base, p, token=None, body=None, **kw: cursor_puts.append((method, p, body)) or {}
            called = []

            def fake_run(cmd, **kwargs):
                called.append(cmd[cmd.index("--model") + 1])
                return self._proc(1, "", "Error: invalid request")

            buf = io.StringIO()
            with mock.patch("subprocess.run", side_effect=fake_run), \
                    mock.patch.dict(os.environ, {"GEMINI_MODEL": ""}, clear=False), \
                    contextlib.redirect_stdout(buf):
                rc = car.run_work(payload["base_url"], TOKEN, path, transport=transport)
        self.assertEqual(rc, 1)
        self.assertEqual(called, ["gemini-3.5-flash"])  # 일반 오류 → 폴백 없음
        self.assertEqual(cursor_puts, [])              # 커서 미갱신
        self.assertIn("커서를 갱신하지 않습니다", buf.getvalue())

    def test_all_models_retryable_failure_leaves_cursor_untouched(self):
        payload = {
            "run_id": "999003", "base_url": "http://127.0.0.1:1",
            "agent": {"id": 42, "name": "테스터", "emp_no": "MO-101", "role": "", "building": "A", "floor": 4, "current_floor": 4},
            "cursor": {"last_chat_id": 10, "checkpoint_note": ""}, "cursor_to": 30,
            "open_calls": [], "messages": [], "counts": {"open_calls": 0, "messages": 0},
        }
        with tempfile.TemporaryDirectory() as td:
            path = os.path.join(td, "payload.json")
            with open(path, "w", encoding="utf-8") as f:
                json.dump(payload, f, ensure_ascii=False)
            cursor_puts = []
            transport = lambda method, base, p, token=None, body=None, **kw: cursor_puts.append((method, p, body)) or {}
            called = []
            seq = iter([(1, "", "503 UNAVAILABLE"), (1, "", "429 RESOURCE_EXHAUSTED")])

            def fake_run(cmd, **kwargs):
                called.append(cmd[cmd.index("--model") + 1])
                return self._proc(*next(seq))

            buf = io.StringIO()
            with mock.patch("subprocess.run", side_effect=fake_run), \
                    mock.patch.dict(os.environ, {"GEMINI_MODEL": ""}, clear=False), \
                    contextlib.redirect_stdout(buf):
                rc = car.run_work(payload["base_url"], TOKEN, path, transport=transport)
        self.assertEqual(rc, 1)
        self.assertEqual(called, ["gemini-3.5-flash", "gemini-3.5-flash-lite"])
        self.assertEqual(cursor_puts, [])

    def test_model_attempt_order(self):
        self.assertEqual(car.model_attempt_order(""), ["gemini-3.5-flash", "gemini-3.5-flash-lite"])
        self.assertEqual(car.model_attempt_order("   "), ["gemini-3.5-flash", "gemini-3.5-flash-lite"])
        self.assertEqual(car.model_attempt_order("gemini-2.5-pro"),
                         ["gemini-2.5-pro", "gemini-3.5-flash-lite"])
        self.assertEqual(car.model_attempt_order("gemini-2.5-pro, gemini-3.5-flash"),
                         ["gemini-2.5-pro", "gemini-3.5-flash", "gemini-3.5-flash-lite"])
        self.assertEqual(car.model_attempt_order("gemini-3.5-flash-lite"), ["gemini-3.5-flash-lite"])
        self.assertEqual(car.model_attempt_order("gemini-3.5-flash,gemini-3.5-flash-lite"),
                         ["gemini-3.5-flash", "gemini-3.5-flash-lite"])
        # 환경변수가 아예 없을 때도 기본 순서
        with mock.patch.dict(os.environ, {}, clear=True):
            self.assertEqual(car.model_attempt_order(), ["gemini-3.5-flash", "gemini-3.5-flash-lite"])

    # ④ 프롬프트 최상단에 실제 POST 필수 문구 확인
    def test_prompt_top_requires_actual_post(self):
        prompt = car.build_prompt({
            "run_id": "999004", "base_url": "https://example.invalid",
            "agent": {"id": 42, "name": "테스터", "emp_no": "MO-101", "role": "", "building": "A", "floor": 4, "current_floor": 4},
            "cursor": {"last_chat_id": 10, "checkpoint_note": ""}, "cursor_to": 30,
            "open_calls": [], "messages": [], "counts": {"open_calls": 0, "messages": 0},
        })
        top = prompt.lstrip()
        self.assertTrue(top.startswith("[최우선 — 실제 전송까지 해야 완료]"))
        self.assertIn("회신 내용을 텍스트로 정리·준비만 하고 끝내지 말 것", top)
        self.assertIn("`POST /api/chat/messages`", top)
        self.assertIn("`POST /api/calls/<id>/accept` → `done`", top)
        self.assertIn("**실제로 호출해 HTTP 200/201 응답을 확인**한 뒤 종료할 것", top)
        self.assertIn("HTTP 200/201", top)
        self.assertLess(top.find("정리·준비만 하고 끝내지 말 것"), top.find("[내 사원증]"))
        self.assertLess(top.find("실제로 호출해 HTTP 200/201 응답을 확인"), top.find("[내 사원증]"))
        # 마무리에서도 한 번 더 확인
        tail = prompt[prompt.find("[마무리]"):]
        self.assertIn("POST /api/chat/messages", tail)
        self.assertIn("HTTP 200/201", tail)


class TestWorkflowYaml(unittest.TestCase):
    def setUp(self):
        try:
            import yaml  # noqa: F401
        except Exception:
            self.skipTest("PyYAML 없음")
        self.raw = WORKFLOW_PATH.read_text(encoding="utf-8")
        self.wf = yaml.safe_load(self.raw)

    def test_schedule_concurrency_permissions(self):
        on_block = self.wf.get("on", self.wf.get(True))  # PyYAML 1.1 은 on 을 True 로 읽는다
        self.assertEqual(on_block["schedule"][0]["cron"], "*/30 * * * *")
        self.assertIn("workflow_dispatch", on_block)
        self.assertEqual(self.wf["permissions"]["contents"], "read")
        self.assertTrue(self.wf["concurrency"]["group"])
        self.assertIs(self.wf["concurrency"]["cancel-in-progress"], False)
        job = self.wf["jobs"]["agent"]
        self.assertEqual(job["runs-on"], "ubuntu-latest")
        self.assertEqual(job["timeout-minutes"], 20)

    def test_gemini_steps_only_when_has_work(self):
        steps = self.wf["jobs"]["agent"]["steps"]
        by_name = {s.get("name"): s for s in steps}
        check = by_name["Check for work (no Gemini call if nothing to do)"]
        self.assertEqual(check["id"], "check")
        self.assertIn("scripts/check_and_run.py check", check["run"])
        self.assertIn("${{ secrets.BAGUN_AGENT_TOKEN }}", check["env"]["BAGUN_AGENT_TOKEN"])
        self.assertNotIn("GEMINI_API_KEY", check["env"])  # check 단계에는 Gemini 키를 넣지 않는다

        cond = "steps.check.outputs.has_work == 'true'"
        for name in ("Set up Node.js", "Install Gemini CLI", "Run Gemini CLI agent"):
            self.assertEqual(by_name[name].get("if"), cond, name)
        node_ver = int(by_name["Set up Node.js"]["with"]["node-version"])
        self.assertGreaterEqual(node_ver, 20)  # 공식 요구사항 Node.js 20+
        self.assertIn("@google/gemini-cli", by_name["Install Gemini CLI"]["run"])

        run_step = by_name["Run Gemini CLI agent"]
        self.assertIn("scripts/check_and_run.py run", run_step["run"])
        self.assertEqual(run_step["env"]["BAGUN_AGENT_TOKEN"], "${{ secrets.BAGUN_AGENT_TOKEN }}")
        self.assertEqual(run_step["env"]["GEMINI_API_KEY"], "${{ secrets.GEMINI_API_KEY }}")
        self.assertEqual(run_step["env"]["GEMINI_CLI_TRUST_WORKSPACE"], "true")

    def test_only_two_secrets_and_no_echo_in_run(self):
        secrets_used = set(re.findall(r"secrets\.([A-Za-z0-9_]+)", self.raw))
        self.assertEqual(secrets_used, {"BAGUN_AGENT_TOKEN", "GEMINI_API_KEY"})
        # 시크릿은 env 로만 주입하고 run 스크립트 안에서 직접 쓰지 않는다
        steps = self.wf["jobs"]["agent"]["steps"]
        for s in steps:
            run = s.get("run") or ""
            self.assertNotIn("secrets.", run)
            self.assertNotIn("echo", run.lower())


if __name__ == "__main__":
    unittest.main(verbosity=2)
