#!/usr/bin/env python3
"""로컬 단위 테스트 (Mock HTTP 서버, 실제 인터넷 접속 없음).

실행:  python3 -m unittest discover -s tests -v
  또는  python3 -m unittest tests.test_check_and_run -v
"""

from __future__ import annotations

import contextlib
import datetime as dt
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
        self.chat_pages = {}     # str(after) -> {"messages": [...], "has_more": bool, "next_after": int}  (mention_me=1 응답)
        self.room_pages = None   # mention 필터 없는 방 전체 응답. None 이면 chat_pages 를 그대로 쓴다.
        self.default_chat = {"messages": [], "has_more": False}
        self.handoff = None      # None 이면 GET /api/handoff 가 404 (서버 v20 배포 전) — dict 면 그 값을 handoff 로 돌려준다
        self.handoff_get_404 = False  # True 면 handoff 가 있어도 GET /api/handoff 만 404 (heartbeat 에는 실림)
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
        if path == "/api/handoff":
            if st.handoff is None or st.handoff_get_404:
                return self._send(404, {"ok": False, "error": f"not found: {path}"})
            return self._send(200, {"ok": True, "handoff": st.handoff, **st.handoff})
        if path == "/api/chat/messages":
            after = qs.get("after", "0")
            want_mention_me = str(qs.get("mention_me") or "").strip().lower() in ("1", "true", "yes", "on")
            pages = st.chat_pages if (want_mention_me or st.room_pages is None) else st.room_pages
            page = pages.get(str(after), st.default_chat)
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
            resp = {
                "ok": True, "agent": st.agent, "official_name": st.agent["name"],
                "name_changed_notice": st.notice, "pending_calls": [],
            }
            if st.handoff is not None:
                resp["handoff"] = st.handoff
            return self._send(200, resp)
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

    def _mention_chat_requests(self):
        """mention_me=1 으로 나를 부른 메시지만 받는 요청(할 일 수집)."""
        return [r for r in self._chat_requests() if r["query"].get("mention_me") == "1"]

    def _room_chat_requests(self):
        """mention 필터 없는 단톡방 전체 요청(내 답글 확인·기준선)."""
        return [r for r in self._chat_requests() if r["query"].get("mention_me") != "1"]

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
            _msg(20, "@테스터 내가 쓴 답글", role="agent", verified=True,
                 sender_name="테스터", sender_id=42),                                         # 내 메시지(다른 메시지보다 먼저)
            _msg(21, "@테스터 이거 확인해줘", role="admin", verified=True),
            _msg(22, "@테스터 이거 봐줘", role="agent", verified=True, sender_name="동료", sender_id=99),
            _msg(23, "@전체 오늘 공지입니다", role="admin", verified=True),
            _msg(24, "✅ @테스터 님이 호출을 수락했습니다.", role="system", verified=False),
            _msg(25, "점심 맛있게 먹어", role="admin", verified=True),                       # 멘션 없음 → 무관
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
        chat_reqs = self._mention_chat_requests()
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
        chat_reqs = self._mention_chat_requests()
        self.assertEqual(len(chat_reqs), 1)  # 이전 기록을 거꾸로 더 읽지 않는다
        self.assertEqual(chat_reqs[0]["query"].get("limit"), str(car.FIRST_RUN_LIMIT))

    # ⑤-1 이미 내가(같은 사원증으로) 나중에 답글을 남긴 메시지는 건너뛴다 (무한 재시도 루프 방지)
    def test_messages_answered_by_later_self_reply_are_skipped(self):
        self.state.cursor["last_chat_id"] = 329
        # mention_me=1 응답에는 내 답글이 보통 안 들어오므로 방 전체(room_pages)에 내 답글을 둔다
        self.state.chat_pages = {"329": {"messages": [
            _msg(331, "@테스터 출근 확인! 자기소개 한 줄만 해줘", role="admin", verified=True),
            _msg(332, "@테스터 출근 확인! 자기소개 한 줄만 해줘!~", role="admin", verified=True),
            _msg(333, "✅ @테스터 님이 호출을 수락했습니다.", role="system", verified=False, call_id=56),
            _msg(335, "☑️ @테스터 님 호출 완료", role="system", verified=False, call_id=56),
            _msg(340, "@테스터 인수인계 문서를 만들어 줘", role="admin", verified=True),
        ], "has_more": False, "next_after": 340}}
        self.state.room_pages = {"329": {"messages": [
            _msg(331, "@테스터 출근 확인! 자기소개 한 줄만 해줘", role="admin", verified=True),
            _msg(332, "@테스터 출근 확인! 자기소개 한 줄만 해줘!~", role="admin", verified=True),
            _msg(333, "✅ @테스터 님이 호출을 수락했습니다.", role="system", verified=False, call_id=56),
            _msg(334, "@바군 대표님, 출근 확인했습니다! 테스터(MO-101)입니다.", role="agent",
                 verified=True, sender_name="테스터", sender_id=42),
            _msg(335, "☑️ @테스터 님 호출 완료", role="system", verified=False, call_id=56),
            _msg(340, "@테스터 인수인계 문서를 만들어 줘", role="admin", verified=True),
        ], "has_more": False, "next_after": 340}}
        res = car.check_work(self.base_url, TOKEN)
        self.assertTrue(res["has_work"])
        # #331·#332 는 내 답글 #334 가 뒤에 올라왔으므로 건너뛰고, #334 보다 뒤에 온 새 지시 #340 은 남긴다
        self.assertEqual([m["id"] for m in res["messages"]], [340])
        self.assertEqual(res["skipped_answered"], [331, 332])
        self.assertEqual(res["cursor_to"], 340)
        # 방 전체를 mention 필터 없이 읽어 내 답글을 확인했다
        self.assertTrue(any(r["query"].get("after") == "329" for r in self._room_chat_requests()))

    def test_check_has_no_work_when_every_message_already_answered(self):
        # 4연속 실패 로그와 같은 상황: #331·#332 에 이미 #334 로 답했고 열린 호출도 없다 → has_work=false
        self.state.cursor["last_chat_id"] = 329
        self.state.calls = []
        self.state.chat_pages = {"329": {"messages": [
            _msg(331, "@테스터 출근 확인!", role="admin", verified=True),
            _msg(332, "@테스터 출근 확인!~", role="admin", verified=True),
        ], "has_more": False, "next_after": 332}}
        self.state.room_pages = {"329": {"messages": [
            _msg(331, "@테스터 출근 확인!", role="admin", verified=True),
            _msg(332, "@테스터 출근 확인!~", role="admin", verified=True),
            _msg(334, "@바군 대표님, 출근 확인했습니다!", role="agent", verified=True,
                 sender_name="테스터", sender_id=42),
        ], "has_more": False, "next_after": 334}}
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            rc = car.cmd_check(self.base_url, TOKEN, self.payload_path)
        self.assertEqual(rc, 0)
        self.assertIn("has_work=false", out.getvalue())
        self.assertFalse(os.path.exists(self.payload_path))  # Gemini 단계로 넘어가지 않는다
        self.assertIn("건너뜁니다", out.getvalue())
        self.assertEqual(self.state.cursor_puts, [])  # check 는 커서를 바꾸지 않는다

    def test_move_notice_is_not_treated_as_answer(self):
        # 서버가 이동 때 자동으로 남기는 '🛗 ...' 알림은 내 답글로 치지 않는다
        self.state.cursor["last_chat_id"] = 10
        self.state.chat_pages = {"10": {"messages": [
            _msg(21, "@테스터 이거 확인해줘", role="admin", verified=True),
        ], "has_more": False, "next_after": 21}}
        self.state.room_pages = {"10": {"messages": [
            _msg(21, "@테스터 이거 확인해줘", role="admin", verified=True),
            _msg(22, "🛗 1층(로비 · 안내)으로 이동했습니다 — 출근", role="agent", verified=True,
                 sender_name="테스터", sender_id=42),
        ], "has_more": False, "next_after": 22}}
        res = car.check_work(self.base_url, TOKEN)
        self.assertTrue(res["has_work"])
        self.assertEqual([m["id"] for m in res["messages"]], [21])
        self.assertEqual(res["skipped_answered"], [])

    def test_self_reply_detected_by_name_without_sender_id(self):
        # sender_id 가 없어도 sender_name 이 내 이름과 같으면 내 답글로 본다
        self.state.cursor["last_chat_id"] = 10
        self.state.chat_pages = {"10": {"messages": [
            _msg(21, "@테스터 안내 부탁해", role="admin", verified=True),
        ], "has_more": False, "next_after": 21}}
        self.state.room_pages = {"10": {"messages": [
            _msg(21, "@테스터 안내 부탁해", role="admin", verified=True),
            _msg(22, "@바군 안내했습니다", role="agent", verified=True, sender_name="테스터"),
        ], "has_more": False, "next_after": 22}}
        res = car.check_work(self.base_url, TOKEN)
        self.assertFalse(res["has_work"])
        self.assertEqual(res["skipped_answered"], [21])


class TestHandoffRelay(MockServerTestCase):
    """v1.3.0 — 공용 자동 인수인계(GET /api/handoff) 자동 백업 릴레이."""

    MY_AGENT = {
        "id": 77, "emp_no": "MO-021", "name": "제민클", "role": "비서실장",
        "building": "B", "floor": 6, "current_floor": 6,  # 실서버 소속: 신관(B동) 6층
    }

    def setUp(self):
        super().setUp()
        self.state.agent = dict(self.MY_AGENT)
        self.state.cursor["last_chat_id"] = 10
        self.state.chat_pages = {"10": {"messages": [], "has_more": False, "next_after": 10}}

    @staticmethod
    def _iso_ago(seconds):
        t = dt.datetime.now(dt.timezone.utc) - dt.timedelta(seconds=seconds)
        return t.replace(microsecond=0).isoformat()

    def _handoff(self, **kw):
        base = {
            "doc_id": 40, "last_chat_id": 350,
            "current_task": "인수인계 문서 정리", "next_action": "3장 요약 보완",
            "notes": "2장까지 완료", "status": "진행 중", "alert_sent_for": "",
            "updated_by": "안티 (MO-020)", "updated_at": self._iso_ago(25 * 60),
        }
        base.update(kw)
        return base

    def _check(self):
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = car.cmd_check(self.base_url, TOKEN, self.payload_path)
        self.assertEqual(rc, 0)
        return buf.getvalue()

    def _load_payload(self):
        with open(self.payload_path, encoding="utf-8") as f:
            return json.load(f)

    # ① GET /api/handoff 가 404(서버 v20 배포 전)여도 오류 없이 정상 종료 (v1.2.1 과 동일)
    def test_handoff_404_is_ignored_without_error(self):
        self.state.handoff = None  # mock 이 404 를 돌려준다
        out = self._check()
        self.assertIn("has_work=false", out)
        self.assertIn("/api/handoff 404", out)
        self.assertFalse(os.path.exists(self.payload_path))
        self.assertEqual(self.state.cursor_puts, [])
        reqs = [r for r in self.state.requests if r["path"] == "/api/handoff"]
        self.assertEqual(len(reqs), 1)                     # GET 한 번 호출
        self.assertEqual(reqs[0]["method"], "GET")
        self.assertEqual(reqs[0]["auth"], f"Bearer {TOKEN}")
        with contextlib.redirect_stdout(io.StringIO()):
            res = car.check_work(self.base_url, TOKEN)
        self.assertIsNone(res["handoff"])
        self.assertFalse(res["handoff_relay"])

    def test_fetch_handoff_other_failures_return_none_without_raising(self):
        def server_error(*_a, **_k):
            raise car.ApiError(500, "boom")

        def network_error(*_a, **_k):
            raise OSError("network down")

        with contextlib.redirect_stdout(io.StringIO()):
            self.assertIsNone(car.fetch_handoff("http://x.invalid", TOKEN, transport=server_error))
            self.assertIsNone(car.fetch_handoff("http://x.invalid", TOKEN, transport=network_error))
            # handoff 객체 없이 평탄 필드만 와도 읽는다
            flat = {"ok": True, "status": "대기", "last_chat_id": "350", "updated_by": "제민클 (MO-021)",
                    "updated_at": "2027-01-02T10:00:00+00:00", "current_task": "t", "next_action": "n", "notes": ""}
            parsed = car.fetch_handoff("http://x.invalid", TOKEN, transport=lambda *a, **k: flat)
            self.assertEqual(parsed["last_chat_id"], 350)
            self.assertEqual(parsed["status"], "대기")
            self.assertIsNone(car.fetch_handoff("http://x.invalid", TOKEN, transport=lambda *a, **k: {"ok": True}))

    # ② status 가 '대기'/'완료' 면 20분이 지나도 릴레이 미발동
    def test_waiting_or_done_status_never_relays_even_when_stale(self):
        for status in ("대기", "완료"):
            with self.subTest(status=status):
                self.state.handoff = self._handoff(status=status, updated_at=self._iso_ago(60 * 60))
                res = car.check_work(self.base_url, TOKEN)
                self.assertFalse(res["handoff_relay"], status)
                self.assertFalse(res["has_work"], status)

    # ③ '진행 중' 이어도 20분 미만이면 미발동 (경계: 1199초 X / 1200초 O)
    def test_in_progress_under_20_minutes_does_not_trigger(self):
        self.state.handoff = self._handoff(updated_at=self._iso_ago(19 * 60))
        res = car.check_work(self.base_url, TOKEN)
        self.assertFalse(res["handoff_relay"])
        self.assertFalse(res["has_work"])

        now = dt.datetime(2027, 1, 2, 12, 0, 0, tzinfo=dt.timezone.utc)
        agent = {"name": "제민클", "emp_no": "MO-021"}
        just_under = self._handoff(updated_at="2027-01-02T11:40:01+00:00")   # 1199초
        exactly = self._handoff(updated_at="2027-01-02T11:40:00+00:00")       # 1200초
        zulu = self._handoff(updated_at="2027-01-02T11:40:00Z")               # Z 표기
        self.assertFalse(car.needs_handoff_relay(just_under, agent, "", now=now))
        self.assertTrue(car.needs_handoff_relay(exactly, agent, "", now=now))
        self.assertTrue(car.needs_handoff_relay(zulu, agent, "", now=now))
        # updated_at 이 없거나 깨졌으면 판단 보류(미발동)
        self.assertFalse(car.needs_handoff_relay(self._handoff(updated_at=""), agent, "", now=now))
        self.assertFalse(car.needs_handoff_relay(self._handoff(updated_at="not-a-date"), agent, "", now=now))
        # updated_by 가 비어 있으면 다른 AI 라고 단정하지 않는다
        self.assertFalse(car.needs_handoff_relay(self._handoff(updated_by=""), agent, "", now=now))
        self.assertFalse(car.needs_handoff_relay(None, agent, "", now=now))

    # ④ '진행 중' 이고 updated_by 가 나 자신(이름 또는 사번)이면 미발동 — 내 작업 자가 감지 방지
    def test_updated_by_me_does_not_trigger(self):
        for updated_by in ("제민클 (MO-021)", "다른이름 (MO-021)", "제민클"):
            with self.subTest(updated_by=updated_by):
                self.state.handoff = self._handoff(updated_by=updated_by, updated_at=self._iso_ago(30 * 60))
                res = car.check_work(self.base_url, TOKEN)
                self.assertFalse(res["handoff_relay"], updated_by)
                self.assertFalse(res["has_work"], updated_by)

    # ⑤ '진행 중' · 다른 AI · 20분 이상 → 발동, 프롬프트에 handoff 정보와 릴레이 지침 포함
    def test_stale_other_ai_handoff_triggers_relay_and_prompt_has_instructions(self):
        self.state.handoff = self._handoff()
        out = self._check()
        self.assertIn("has_work=true", out)
        self.assertIn("인수인계 백업 릴레이 1건", out)
        self.assertIn("인수인계 백업 릴레이 발동", out)
        self.assertTrue(os.path.exists(self.payload_path))
        self.assertEqual(self.state.cursor_puts, [])   # check 는 커서를 바꾸지 않는다

        payload = self._load_payload()
        self.assertTrue(payload["has_work"])
        self.assertTrue(payload["handoff_relay"])
        self.assertEqual(payload["counts"]["handoff_relay"], 1)
        self.assertEqual(payload["cursor_to"], 10)
        h = payload["handoff"]
        for key in ("status", "last_chat_id", "current_task", "next_action", "notes", "updated_by", "updated_at"):
            self.assertIn(key, h)
        self.assertEqual(h["status"], "진행 중")
        self.assertEqual(h["last_chat_id"], 350)
        self.assertEqual(h["updated_by"], "안티 (MO-020)")
        self.assertEqual(payload["handoff_relay_key"], f"{h['updated_at']}#350")
        # 실서버 소속(신관 B동 6층) 유지 — check 결과 agent 도 heartbeat 도 덮어쓰지 않는다
        self.assertEqual(payload["agent"]["building"], "B")
        self.assertEqual(payload["agent"]["floor"], 6)

        prompt = car.build_prompt(payload)
        # handoff 현재 상태 7개 필드가 모두 프롬프트에 실린다
        for expected in ("진행 중", "350", "인수인계 문서 정리", "3장 요약 보완", "2장까지 완료",
                         "안티 (MO-020)", h["updated_at"]):
            self.assertIn(expected, prompt)
        self.assertIn("[공용 인수인계(handoff) — 출근하면 최우선으로 확인]", prompt)
        self.assertIn("handoff.last_chat_id 이후의 단톡방(GET /api/chat/messages?after=<handoff.last_chat_id>", prompt)
        self.assertIn("호출(GET /api/calls)", prompt)
        self.assertIn("이번 주기 백업 릴레이로 깨워졌는가: 예", prompt)
        # 백업 릴레이 핵심 지침 문구
        self.assertIn("[자동 백업 릴레이 — 안티 중단 건 이어받기]", prompt)
        self.assertIn("문서 작성·정리·요약·리서치·단순 점검(누락 확인 등)", prompt)
        self.assertIn("[백업 완료]", prompt)
        self.assertIn("PATCH /api/handoff", prompt)
        self.assertIn("복잡한 코드 수정·서버 배포·디버깅·외부 파일 작업", prompt)
        self.assertIn(
            "@바군 [안티 교대 필요] {updated_by}의 작업({current_task})은 코드/심화 작업이라 대기 상태로 유지했습니다. "
            "다음 안티를 깨워 주세요.",
            prompt,
        )
        # 정기 당직·자기 명칭·상태 유지 규칙
        self.assertIn("제민클 (MO-021)", prompt)
        self.assertIn("@제민클", prompt)
        self.assertIn("@MO-021", prompt)
        self.assertIn("@제민CLD", prompt)   # 호환 별칭으로만 남긴다
        self.assertIn("handoff.status 는 반드시 \"대기\" 로 유지", prompt)
        self.assertIn("/api/handoff", prompt)
        self.assertIn("GET   /api/handoff", prompt)
        self.assertNotIn(TOKEN, prompt)

    # ⑥ 같은 정체 건은 커서 checkpoint_note 표식으로 한 번만 릴레이 + 새 정체 건이면 다시 발동
    def test_relay_dedupe_via_cursor_note_and_new_stall_retriggers(self):
        self.state.handoff = self._handoff()
        self._check()
        payload = self._load_payload()
        key = payload["handoff_relay_key"]

        # run 성공 → 커서 메모 끝에 표식이 남는다
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = car.run_work(
                self.base_url, TOKEN, self.payload_path,
                gemini_runner=lambda prompt: (0, json.dumps({"response": "@바군 [백업 완료] 정리했습니다."}, ensure_ascii=False), ""),
            )
        self.assertEqual(rc, 0)
        self.assertEqual(len(self.state.cursor_puts), 1)
        note = self.state.cursor_puts[0]["checkpoint_note"]
        self.assertIn("처리 완료", note)
        self.assertTrue(note.endswith(f"{car.HANDOFF_RELAY_NOTE_PREFIX}{key}"), note)
        self.assertLessEqual(len(note), car.CURSOR_NOTE_LIMIT)
        self.assertEqual(car.extract_handoff_relay_key(note), key)

        # 다음 주기: 서버 커서에 그 메모가 저장돼 있고 handoff 는 그대로 → 같은 정체 건은 다시 깨우지 않는다
        self.state.cursor["checkpoint_note"] = note
        self.state.chat_pages = {"10": {"messages": [], "has_more": False, "next_after": 10}}
        out = self._check()
        self.assertIn("has_work=false", out)
        res = car.check_work(self.base_url, TOKEN)
        self.assertFalse(res["handoff_relay"])
        self.assertFalse(res["has_work"])

        # 새 정체 건(updated_at·last_chat_id 가 바뀜)이면 다시 발동
        self.state.handoff = self._handoff(updated_at=self._iso_ago(21 * 60), last_chat_id=360)
        res2 = car.check_work(self.base_url, TOKEN)
        self.assertTrue(res2["handoff_relay"])
        self.assertTrue(res2["has_work"])
        self.assertEqual(res2["handoff_relay_key"], f"{self.state.handoff['updated_at']}#360")

    # ⑦ 릴레이가 아닌 일반 실행이 이어져도 이전 표식을 잃지 않는다 (표식 유실로 중복 릴레이 방지)
    def test_normal_run_keeps_previous_relay_marker(self):
        prev_key = "2027-01-02T11:00:00+00:00#350"
        self.state.cursor["checkpoint_note"] = f"이전 메모 · {car.HANDOFF_RELAY_NOTE_PREFIX}{prev_key}"
        self.state.handoff = self._handoff(updated_at="2027-01-02T11:00:00+00:00", last_chat_id=350)
        self.state.chat_pages = {"10": {"messages": [
            _msg(21, "@제민클 오늘 정리해줘", role="admin", verified=True),
        ], "has_more": False, "next_after": 21}}
        res = car.check_work(self.base_url, TOKEN)
        self.assertTrue(res["has_work"])
        self.assertFalse(res["handoff_relay"])                    # 이미 릴레이한 정체 건
        self.assertEqual(res["handoff_relay_key"], prev_key)      # 이전 표식을 그대로 이어받는다
        self.assertTrue(res["handoff"])                           # handoff 정보는 프롬프트에 계속 전달
        prompt = car.build_prompt(res)
        self.assertIn("이번 주기 백업 릴레이로 깨워졌는가: 아니오", prompt)
        self.assertIn("인수인계 문서 정리", prompt)
        note = car.build_cursor_note(res)
        self.assertTrue(note.endswith(f"{car.HANDOFF_RELAY_NOTE_PREFIX}{prev_key}"), note)

    def test_cursor_note_marker_fits_500_char_limit(self):
        key = "2027-01-02T11:00:00+00:00#350"
        note = car.build_cursor_note({"counts": {"open_calls": 0, "messages": 0}, "handoff_relay_key": key})
        self.assertLessEqual(len(note), 500)
        self.assertTrue(note.endswith(f"{car.HANDOFF_RELAY_NOTE_PREFIX}{key}"))
        # 표식이 없으면 기존(v1.2.1) 메모 그대로
        plain = car.build_cursor_note({"counts": {"open_calls": 1, "messages": 2}})
        self.assertIn("호출 1건, 메시지 2건", plain)
        self.assertNotIn(car.HANDOFF_RELAY_NOTE_PREFIX, plain)

    # ⑧ heartbeat 는 실서버 소속(floor/building)을 덮어쓰지 않는다
    def test_heartbeat_does_not_send_floor_or_building(self):
        with contextlib.redirect_stdout(io.StringIO()):
            res = car.check_work(self.base_url, TOKEN)
        hb = [r for r in self.state.requests if r["path"] == "/api/agents/heartbeat"][0]
        body = hb["body"] or {}
        for forbidden in ("floor", "current_floor", "building"):
            self.assertNotIn(forbidden, body)
        # /api/agents/me 가 알려준 신관(B동) 6층을 그대로 유지
        self.assertEqual(res["agent"]["building"], "B")
        self.assertEqual(res["agent"]["floor"], 6)
        self.assertEqual(res["agent"]["current_floor"], 6)

    # ⑨ GET /api/handoff 가 404 여도 heartbeat 응답에 handoff 가 실려 오면 그 값을 쓴다
    def test_heartbeat_handoff_is_used_when_get_handoff_404(self):
        self.state.handoff = self._handoff()
        self.state.handoff_get_404 = True
        with contextlib.redirect_stdout(io.StringIO()):
            res = car.check_work(self.base_url, TOKEN)
        self.assertTrue(res["handoff_relay"])
        self.assertTrue(res["has_work"])
        self.assertEqual(res["handoff"]["updated_by"], "안티 (MO-020)")
        self.assertEqual(res["handoff"]["last_chat_id"], 350)

    # ⑩ 멘션 별칭 호환 — 공식 이름이 '제민클'이어도 '@제민CLD' 멘션을 나로 본다 (반대도)
    def test_mention_alias_jeamin_cld_and_jeamincl_compatible(self):
        self.state.chat_pages = {"10": {"messages": [
            _msg(21, "@제민CLD 확인해줘", role="admin", verified=True),
        ], "has_more": False, "next_after": 21}}
        with contextlib.redirect_stdout(io.StringIO()):
            res = car.check_work(self.base_url, TOKEN)      # 이름: 제민클 (MO-021)
        self.assertTrue(res["has_work"])
        self.assertIn("mention_me", res["messages"][0]["tags"])
        # 반대 방향: 공식 이름이 '제민CLD'이고 메시지가 '@제민클'
        self.state.agent = {"id": 77, "emp_no": "MO-021", "name": "제민CLD", "role": "비서실장",
                            "building": "B", "floor": 6, "current_floor": 6}
        self.state.chat_pages = {"10": {"messages": [
            _msg(22, "@제민클 확인해줘", role="admin", verified=True),
        ], "has_more": False, "next_after": 22}}
        with contextlib.redirect_stdout(io.StringIO()):
            res2 = car.check_work(self.base_url, TOKEN)
        self.assertIn("mention_me", res2["messages"][0]["tags"])
        # 남의 멘션은 여전히 나로 보지 않는다
        self.state.agent = dict(self.MY_AGENT)
        self.state.chat_pages = {"10": {"messages": [
            _msg(23, "@안티 확인해줘", role="admin", verified=True),
        ], "has_more": False, "next_after": 23}}
        with contextlib.redirect_stdout(io.StringIO()):
            res3 = car.check_work(self.base_url, TOKEN)
        self.assertFalse(res3["has_work"])


class TestRunMode(MockServerTestCase):
    # ⑤ 실패 시 커서 미갱신 — 진짜 오류(인증 오류 등)는 기존처럼 rc 1
    #    (할당량/과부하 같은 일시 오류는 v1.2.1부터 rc 0으로 끝나며 TestTransientQuotaError에서 따로 확인한다)
    def test_failure_does_not_advance_cursor(self):
        self._write_sample_payload(cursor_to=30)
        with mock.patch.dict(os.environ, {"GEMINI_API_KEY": "AIzaunittestkey1234567890"}, clear=False):
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                rc = car.run_work(
                    self.base_url, TOKEN, self.payload_path,
                    gemini_runner=lambda prompt: (1, '{"error":{"message":"Invalid API key"},"response":""}', "stderr"),
                )
        self.assertEqual(rc, 1)
        self.assertEqual(self.state.cursor_puts, [])
        self.assertEqual(self.state.cursor["last_chat_id"], 10)  # 그대로
        self.assertEqual(self._put_requests(), [])
        self.assertNotIn("[일시 오류]", buf.getvalue())  # 진짜 오류는 정상 종료로 숨기지 않는다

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

    # ⑧-1 종료 오류로 끝났어도 이번 실행 중 내 답글이 새로 올라왔으면 정상 완료로 보고 커서 갱신
    def _work_payload(self, cursor, cursor_to, message_ids, open_calls=None):
        payload = self._sample_payload(cursor_to=cursor_to)
        payload["cursor"]["last_chat_id"] = cursor
        payload["messages"] = [
            {"id": mid, "created_at": None, "sender_name": "바군", "sender_type": "admin",
             "sender_id": None, "sender_role": "admin", "sender_verified": True,
             "trust": "대표(바군) 공식 지시 — 반드시 처리", "tags": ["mention_me", "admin_command"],
             "call_id": None, "content": f"@{mid} 지시"}
            for mid in message_ids
        ]
        payload["open_calls"] = open_calls or []
        payload["counts"] = {"open_calls": len(payload["open_calls"]), "messages": len(payload["messages"]),
                             "fetched_messages": len(payload["messages"]), "skipped_answered": 0}
        return payload

    def _write_payload_obj(self, payload):
        with open(self.payload_path, "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False)

    def _self_reply_room(self, baseline, new_messages, old_latest=None):
        """run 시작 기준선(baseline)과 그 이후에 새로 올라온 메시지들로 단톡방 mock 을 구성한다."""
        latest_at_start = old_latest if old_latest is not None else baseline
        self.state.room_pages = {
            "0": {"messages": [_msg(latest_at_start, "@테스터 최신 메시지", role="admin", verified=True)],
                  "has_more": False, "next_after": latest_at_start},
            str(baseline): {"messages": new_messages, "has_more": False,
                            "next_after": max([baseline] + [m["id"] for m in new_messages])},
        }

    def test_failed_exit_with_new_self_reply_during_run_updates_cursor(self):
        # 4연속 실패의 그 상황: CLI 가 #334 답글과 호출 완료를 마친 뒤 할당량 오류로 종료(rc=1)
        payload = self._work_payload(cursor=329, cursor_to=332, message_ids=[331, 332])
        self._write_payload_obj(payload)
        self._self_reply_room(baseline=332, new_messages=[
            _msg(333, "✅ @테스터 님이 호출을 수락했습니다.", role="system", verified=False, call_id=56),
            _msg(334, "@바군 대표님, 출근 확인했습니다!", role="agent", verified=True,
                 sender_name="테스터", sender_id=42),
            _msg(335, "☑️ @테스터 님 호출 완료", role="system", verified=False, call_id=56),
        ])
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = car.run_work(
                self.base_url, TOKEN, self.payload_path,
                gemini_runner=lambda prompt: (1, "", "RetryableQuotaError: You exceeded your current quota"),
            )
        logged = buf.getvalue()
        self.assertEqual(rc, 0)
        self.assertEqual(len(self.state.cursor_puts), 1)
        put = self.state.cursor_puts[0]
        self.assertEqual(put["last_chat_id"], 332)   # 이번 작업에 포함된 마지막 메시지까지
        self.assertIn("#334", put["checkpoint_note"])
        self.assertIn("답글", put["checkpoint_note"])
        self.assertIn("이미 답글을 전송한 것으로 보고", logged)
        self.assertIn("커서를 갱신합니다", logged)
        # 작업이 실제로 끝난 것이므로 일시 오류(정상 종료) 안내는 찍지 않는다
        self.assertNotIn(car.TRANSIENT_ERROR_LOG_LINE, logged)

    def test_self_reply_completion_requires_all_payload_messages_answered(self):
        # 새 답글 id 보다 뒤에 남은 작업 메시지가 있으면 그 메시지는 아직 답하지 않은 것으로 본다
        payload = self._work_payload(cursor=329, cursor_to=340, message_ids=[331, 340])
        complete, reason = car.self_reply_completes_payload(payload, 334, self.base_url, TOKEN)
        self.assertFalse(complete)
        self.assertIn("#340", reason)
        # 모든 작업 메시지보다 뒤에 답글이 올라왔고 열린 호출도 없으면 완료
        complete2, reason2 = car.self_reply_completes_payload(payload, 341, self.base_url, TOKEN)
        self.assertTrue(complete2, reason2)

    def test_failed_exit_with_reply_but_unfinished_call_keeps_cursor(self):
        # 답글은 올라왔지만 열린 호출이 아직 pending 이면 완료가 아니다
        call = {"id": 56, "target_id": 42, "target_name": "테스터", "source": "mention",
                "mode": "chat", "floor": None, "message": "@멘션 호출", "status": "pending",
                "created_at": None, "updated_at": None}
        payload = self._work_payload(
            cursor=329, cursor_to=332, message_ids=[331, 332],
            open_calls=[{"id": 56, "status": "pending", "message": "@멘션 호출"}],
        )
        self._write_payload_obj(payload)
        self.state.calls = [call]
        self._self_reply_room(baseline=332, new_messages=[
            _msg(334, "@바군 대표님, 확인 중입니다.", role="agent", verified=True,
                 sender_name="테스터", sender_id=42),
        ])
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = car.run_work(
                self.base_url, TOKEN, self.payload_path,
                gemini_runner=lambda prompt: (1, "", "RetryableQuotaError: quota"),
            )
        # 할당량 오류(일시 오류)지만 답글만 있고 호출이 아직 pending → 완료가 아니므로 커서 미갱신.
        # v1.2.1: 일시 오류이므로 실패 메일 방지를 위해 종료 코드는 0 (다음 주기에 다시 시도)
        self.assertEqual(rc, 0)
        self.assertEqual(self.state.cursor_puts, [])
        logged = buf.getvalue()
        self.assertIn("완료되지 않은 호출", logged)
        self.assertIn(car.TRANSIENT_ERROR_LOG_LINE, logged)
        self.assertNotIn("이미 답글을 전송한 것으로 보고", logged)

    def test_failed_exit_with_reply_and_finished_call_completes(self):
        call = {"id": 56, "target_id": 42, "target_name": "테스터", "source": "mention",
                "mode": "chat", "floor": None, "message": "@멘션 호출", "status": "done",
                "created_at": None, "updated_at": None}
        payload = self._work_payload(
            cursor=329, cursor_to=332, message_ids=[331, 332],
            open_calls=[{"id": 56, "status": "pending", "message": "@멘션 호출"}],
        )
        self._write_payload_obj(payload)
        self.state.calls = [call]
        self._self_reply_room(baseline=332, new_messages=[
            _msg(334, "@바군 대표님, 출근 확인했습니다!", role="agent", verified=True,
                 sender_name="테스터", sender_id=42),
        ])
        with contextlib.redirect_stdout(io.StringIO()):
            rc = car.run_work(
                self.base_url, TOKEN, self.payload_path,
                gemini_runner=lambda prompt: (1, "", "RetryableQuotaError: quota"),
            )
        self.assertEqual(rc, 0)
        self.assertEqual([p["last_chat_id"] for p in self.state.cursor_puts], [332])

    def test_old_self_reply_before_run_start_is_not_counted(self):
        # run 시작 전에 이미 있던 옛 답글은 이번 실행의 성과가 아니다 → 실패로 처리, 커서 미갱신
        payload = self._work_payload(cursor=329, cursor_to=340, message_ids=[340])
        self._write_payload_obj(payload)
        self.state.room_pages = {
            "0": {"messages": [_msg(340, "@테스터 새 지시", role="admin", verified=True)],
                  "has_more": False, "next_after": 340},
            # after=340 이후 새 메시지 없음 → default_chat(빈 목록)
        }
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = car.run_work(
                self.base_url, TOKEN, self.payload_path,
                gemini_runner=lambda prompt: (1, "", "RetryableQuotaError: quota"),
            )
        # 옛 답글은 이번 실행의 성과로 치지 않는다 → 커서 미갱신.
        # 할당량 오류(일시 오류)라 v1.2.1부터는 실패 메일 방지를 위해 종료 코드 0으로 끝난다.
        self.assertEqual(rc, 0)
        self.assertEqual(self.state.cursor_puts, [])
        logged = buf.getvalue()
        self.assertNotIn("이미 답글을 전송한 것으로 보고", logged)
        self.assertIn(car.TRANSIENT_ERROR_LOG_LINE, logged)


class TestTransientQuotaError(MockServerTestCase):
    """v1.2.1 — 할당량/과부하 일시 오류는 '커서 유지 + 정상 종료(0)', 진짜 오류는 종료 코드 1."""

    # 일시적 할당량/과부하 → 커서 유지, 종료 코드 0 (GitHub Actions 'Run failed' 메일 도배 방지)
    TRANSIENT_CASES = {
        "429": (1, "", "HTTP 429 Too Many Requests"),
        "RESOURCE_EXHAUSTED": (1, '{"error":{"message":"429 RESOURCE_EXHAUSTED"}}', ""),
        "RetryableQuotaError": (
            1, "",
            "RetryableQuotaError: You exceeded your current quota ... "
            "generate_content_free_tier_input_token_count, limit: 250000, model: gemini-3.5-flash-lite",
        ),
        "quota": (1, "", "exceeded your current quota"),
        "too many requests": (1, "", "Too Many Requests"),
        "rate limit": (1, "", "Rate limit exceeded"),
        "rate-limit": (1, "", "rate-limit error"),
        "503": (1, "", "Error: 503 Service Unavailable"),
        "UNAVAILABLE": (1, "", "Status UNAVAILABLE"),
        "high demand": (1, "", "The model is overloaded due to high demand"),
        "rc0 JSON error quota": (0, '{"response":"","error":{"message":"429 RESOURCE_EXHAUSTED: quota"}}', ""),
        # 2027-01-02 실제 실패 로그(종료 코드 173) 문구 그대로
        "실제 로그 rc173 RetryableQuotaError": (
            173, "",
            "Warning: 256-color support not detected. YOLO mode is enabled. Ripgrep is not available. "
            "Error when talking to Gemini API RetryableQuotaError: You exceeded your current quota, "
            "please check your plan and billing details. Quota exceeded for metric: "
            "generativelanguage.googleapis.com/generate_content_free_tier_input_token_count, "
            "limit: 250000, model: gemini-3.5-flash-lite, description: Generate content input tokens "
            "per minute limit exceeded on Free Tier. Please retry in 46.412417388s. Suggested retry after 46s.",
        ),
    }

    # 진짜 오류 → 기존처럼 커서 유지, 종료 코드 1
    REAL_ERROR_CASES = {
        "Invalid API key": (1, '{"error":{"message":"Invalid API key"}}', ""),
        "API key not valid": (1, "", "API key not valid. Please pass a valid API key."),
        "401": (1, "", "HTTP 401 Unauthorized"),
        "403": (1, "", "HTTP 403 Forbidden"),
        "ModelNotFoundError": (1, "", "ModelNotFoundError: models/gemini-3.5-flash is not found"),
        "ModelNotFoundError + quota 문구": (1, "", "ModelNotFoundError: model not found (quota list unavailable)"),
        "코드 버그(KeyError)": (1, "", "Traceback (most recent call last): KeyError: 'response'"),
        "설정 오류(gemini CLI 없음)": (127, "", "gemini CLI를 찾을 수 없습니다. (npm install -g @google/gemini-cli 필요)"),
        "타임아웃": (124, "", "gemini CLI 실행 시간 초과(900초)"),
        "네트워크 오류": (1, "", "getaddrinfo ENOTFOUND generativelanguage.googleapis.com"),
        "invalid argument": (0, '{"response":"","error":{"message":"invalid argument"}}', ""),
    }

    EXACT_LOG_LINE = (
        "[일시 오류] 할당량/과부하로 다음 주기에 재시도합니다 "
        "(커서 유지, GitHub 실패 메일 방지 위해 정상 종료)"
    )

    def _run(self, result):
        self._write_sample_payload(cursor_to=30)
        buf = io.StringIO()
        with mock.patch.dict(os.environ, {"GEMINI_API_KEY": "AIzaunittestkey1234567890"}, clear=False):
            with contextlib.redirect_stdout(buf):
                rc = car.run_work(
                    self.base_url, TOKEN, self.payload_path,
                    gemini_runner=lambda prompt: result,
                )
        return rc, buf.getvalue()

    def test_log_line_text_is_exact(self):
        self.assertEqual(car.TRANSIENT_ERROR_LOG_LINE, self.EXACT_LOG_LINE)

    def test_is_transient_quota_error_classification(self):
        for label, res in self.TRANSIENT_CASES.items():
            with self.subTest(transient=label):
                self.assertTrue(car.is_transient_quota_error(*res), label)
        for label, res in self.REAL_ERROR_CASES.items():
            with self.subTest(real=label):
                self.assertFalse(car.is_transient_quota_error(*res), label)
        # 성공은 일시 오류가 아니다
        self.assertFalse(car.is_transient_quota_error(0, '{"response":"ok"}', ""))

    def test_transient_errors_exit_zero_keep_cursor_and_log_one_line(self):
        for label, res in self.TRANSIENT_CASES.items():
            with self.subTest(label=label):
                self.state.reset()
                rc, logged = self._run(res)
                # GitHub Actions 'Run failed' 실패 메일 방지: 정상 종료 코드 0
                self.assertEqual(rc, 0, label)
                # 커서는 갱신하지 않는다 (다음 주기에 같은 작업을 안전하게 재시도)
                self.assertEqual(self.state.cursor_puts, [], label)
                self.assertEqual(self.state.cursor["last_chat_id"], 10, label)
                self.assertEqual(self._put_requests(), [], label)
                # 정해진 안내 로그가 정확히 1줄 찍힌다
                self.assertEqual(logged.count(car.TRANSIENT_ERROR_LOG_LINE), 1, label)
                self.assertEqual(logged.count("[일시 오류]"), 1, label)
                self.assertNotIn("커서를 갱신하지 않습니다", logged, label)

    def test_real_errors_exit_one_and_do_not_print_transient_line(self):
        for label, res in self.REAL_ERROR_CASES.items():
            with self.subTest(label=label):
                self.state.reset()
                rc, logged = self._run(res)
                self.assertEqual(rc, 1, label)
                self.assertEqual(self.state.cursor_puts, [], label)
                self.assertNotIn("[일시 오류]", logged, label)
                self.assertIn("커서를 갱신하지 않습니다", logged, label)

    def test_main_exit_code_transient_zero_vs_real_one(self):
        # CLI(main)까지 포함한 종료 코드 확인 — subprocess.run 으로 gemini CLI 를 흉내 낸다
        self._write_sample_payload(cursor_to=30)
        env = {
            "BAGUN_AGENT_TOKEN": TOKEN, "GEMINI_API_KEY": "AIzaunittestkey1234567890",
            "BAGUN_BASE_URL": self.base_url,
            "GEMINI_MODEL": "", car.QUOTA_COOLDOWN_ENV: "0",
        }

        def fake_run(result):
            def _run(cmd, **kwargs):
                p = mock.MagicMock()
                p.returncode, p.stdout, p.stderr = result
                return p
            return _run

        with mock.patch.dict(os.environ, env, clear=False), \
                mock.patch("check_and_run.time.sleep", return_value=None):
            with mock.patch("subprocess.run", side_effect=fake_run((1, "", "429 RESOURCE_EXHAUSTED"))):
                buf = io.StringIO()
                with contextlib.redirect_stdout(buf):
                    rc = car.main(["run", "--payload", self.payload_path])
            self.assertEqual(rc, 0)
            self.assertEqual(self.state.cursor_puts, [])
            self.assertIn(car.TRANSIENT_ERROR_LOG_LINE, buf.getvalue())

            with mock.patch("subprocess.run", side_effect=fake_run((1, "", "Invalid API key"))):
                with contextlib.redirect_stdout(io.StringIO()):
                    rc = car.main(["run", "--payload", self.payload_path])
            self.assertEqual(rc, 1)
            self.assertEqual(self.state.cursor_puts, [])


class TestModelFallback(unittest.TestCase):
    """모델 자동 폴백 (gemini-3.5-flash → gemini-3.5-flash-lite)."""

    def _proc(self, rc, stdout, stderr=""):
        p = mock.MagicMock()
        p.returncode = rc
        p.stdout = stdout
        p.stderr = stderr
        return p

    def _run_default_runner(self, responses, env_model="", env_extra=None, budget=None):
        """default_gemini_runner 를 subprocess.run mocking 으로 실행하고 호출된 모델 순서를 돌려준다.

        실제로 기다리지 않도록 sleep 을 주입해 기록하고(self.last_sleeps), 쿨다운 환경변수는 기본 '비움'(→ 65초)이다.
        """
        calls = []
        sleeps = []
        seq = iter(responses)

        def fake_run(cmd, **kwargs):
            model = cmd[cmd.index("--model") + 1]
            calls.append({"model": model, "cmd": list(cmd), "input": kwargs.get("input"), "timeout": kwargs.get("timeout")})
            try:
                rc, out, err = next(seq)
            except StopIteration:
                raise AssertionError(f"예상보다 많이 실행됨: {model}")
            return self._proc(rc, out, err)

        env = {"GEMINI_MODEL": env_model, car.QUOTA_COOLDOWN_ENV: ""}
        if env_extra:
            env.update(env_extra)
        kwargs = {"sleep": sleeps.append}
        if budget is not None:
            kwargs["budget"] = budget
        buf = io.StringIO()
        with mock.patch("subprocess.run", side_effect=fake_run), \
                mock.patch.dict(os.environ, env, clear=False), \
                contextlib.redirect_stdout(buf):
            rc, out, err = car.default_gemini_runner("프롬프트 본문", **kwargs)
        self.last_sleeps = sleeps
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
                # 할당량/속도 제한은 65초, 과부하는 5초 — 종류에 맞는 쿨다운
                kind = car.fallback_error_kind(*first)
                self.assertEqual(self.last_sleeps, [65.0 if kind == "quota" else 5.0], label)

    # ②-1 할당량/속도 제한이면 다음 모델 부르기 전에 기본 65초 쿨다운
    def test_quota_error_waits_65s_before_fallback(self):
        ok = json.dumps({"response": "쿨다운 뒤 폴백 성공"}, ensure_ascii=False)
        quota_cases = {
            "429": (1, "", "HTTP 429 Too Many Requests"),
            "RESOURCE_EXHAUSTED": (1, '{"error":{"message":"429 RESOURCE_EXHAUSTED"}}', ""),
            "RetryableQuotaError": (
                1, "",
                "RetryableQuotaError: You exceeded your current quota ... "
                "generate_content_free_tier_input_token_count, limit: 250000, model: gemini-3.5-flash-lite",
            ),
            "quota": (1, "", "exceeded your current quota"),
            "rate limit": (1, "", "Rate limit exceeded, please retry in 34.2s"),
        }
        for label, first in quota_cases.items():
            with self.subTest(label=label):
                rc, out, _err, calls, logged = self._run_default_runner([first, (0, ok, "")])
                self.assertEqual(rc, 0, label)
                self.assertEqual([c["model"] for c in calls],
                                 ["gemini-3.5-flash", "gemini-3.5-flash-lite"], label)
                self.assertEqual(self.last_sleeps, [65.0], label)
                self.assertIn("쿨다운", logged)
                self.assertIn("자동 재시도", logged)

    def test_quota_cooldown_env_override(self):
        ok = json.dumps({"response": "ok"}, ensure_ascii=False)
        quota = (1, "", "429 RESOURCE_EXHAUSTED")
        # 0 → 대기 없음
        rc, _out, _err, calls, _logged = self._run_default_runner(
            [quota, (0, ok, "")], env_extra={car.QUOTA_COOLDOWN_ENV: "0"})
        self.assertEqual(rc, 0)
        self.assertEqual(self.last_sleeps, [])
        self.assertEqual([c["model"] for c in calls], ["gemini-3.5-flash", "gemini-3.5-flash-lite"])
        # 값 지정 → 그 초만큼
        self._run_default_runner([quota, (0, ok, "")], env_extra={car.QUOTA_COOLDOWN_ENV: "7"})
        self.assertEqual(self.last_sleeps, [7.0])
        # 잘못된 값 → 기본 65초
        for bad in ("abc", "-3", ""):
            self._run_default_runner([quota, (0, ok, "")], env_extra={car.QUOTA_COOLDOWN_ENV: bad})
            self.assertEqual(self.last_sleeps, [65.0], bad)

    def test_quota_cooldown_seconds_default_and_parse(self):
        with mock.patch.dict(os.environ, {}, clear=True):
            self.assertEqual(car.quota_cooldown_seconds(), 65.0)
        self.assertEqual(car.DEFAULT_QUOTA_COOLDOWN_SEC, 65)
        self.assertEqual(car.quota_cooldown_seconds(""), 65.0)
        self.assertEqual(car.quota_cooldown_seconds("0"), 0.0)
        self.assertEqual(car.quota_cooldown_seconds("12"), 12.0)

    # ②-2 과부하·모델 미지원만 있으면 5초 이내 짧은 대기(또는 즉시 폴백)
    def test_overload_or_model_not_found_waits_at_most_5s(self):
        ok = json.dumps({"response": "폴백 성공"}, ensure_ascii=False)
        cases = {
            "503": (1, "", "Error: 503 Service Unavailable"),
            "UNAVAILABLE": (1, "", "Status UNAVAILABLE"),
            "ModelNotFoundError": (1, "", "ModelNotFoundError: models/gemini-3.5-flash is not found"),
            "high demand": (1, "", "The model is overloaded due to high demand"),
        }
        for label, first in cases.items():
            with self.subTest(label=label):
                rc, _out, _err, calls, _logged = self._run_default_runner([first, (0, ok, "")])
                self.assertEqual(rc, 0, label)
                self.assertEqual([c["model"] for c in calls],
                                 ["gemini-3.5-flash", "gemini-3.5-flash-lite"], label)
                self.assertEqual(len(self.last_sleeps), 1, label)
                self.assertGreater(self.last_sleeps[0], 0, label)
                self.assertLessEqual(self.last_sleeps[0], 5.0, label)

    def test_suggested_retry_hint_extends_quota_cooldown(self):
        ok = json.dumps({"response": "ok"}, ensure_ascii=False)
        # 실제 문구: 'RetryableQuotaError ... Please retry in 34.2s' → 기본 65초 유지
        real = (
            "RetryableQuotaError: You exceeded your current quota ... "
            "Quota exceeded for metric: generate_content_free_tier_input_token_count, limit: 250000 "
            "... Please retry in 34.207247616s. Suggested retry after 34s."
        )
        rc, _o, _e, _c, _l = self._run_default_runner([(1, "", real), (0, ok, "")])
        self.assertEqual(rc, 0)
        self.assertEqual(self.last_sleeps, [65.0])
        # 안내가 65초보다 길면 그만큼 더 기다린다 (90s → 91초)
        self._run_default_runner([(1, "", "429 RESOURCE_EXHAUSTED: Please retry in 90s"), (0, ok, "")])
        self.assertEqual(self.last_sleeps, [91.0])
        # 힌트는 180초를 넘지 않는다
        self.assertEqual(car.suggested_retry_seconds("", "Please retry in 900s"), 180.0)
        self.assertIsNone(car.suggested_retry_seconds("", "Invalid API key"))
        with mock.patch.dict(os.environ, {car.QUOTA_COOLDOWN_ENV: "0"}, clear=False):
            self.assertEqual(car.fallback_wait_seconds("quota", "", "Please retry in 90s"), 91.0)
            self.assertEqual(car.fallback_wait_seconds("quota", "", "429 quota"), 0.0)

    def test_fallback_error_kind_classification(self):
        self.assertEqual(car.fallback_error_kind(1, "", "HTTP 429 Too Many Requests"), "quota")
        self.assertEqual(car.fallback_error_kind(1, "", "RESOURCE_EXHAUSTED"), "quota")
        self.assertEqual(car.fallback_error_kind(1, "", "RetryableQuotaError: quota exceeded"), "quota")
        self.assertEqual(car.fallback_error_kind(1, "", "503 UNAVAILABLE"), "overload")
        self.assertEqual(car.fallback_error_kind(1, "", "ModelNotFoundError: x"), "overload")
        self.assertIsNone(car.fallback_error_kind(1, "", "Invalid API key"))
        self.assertIsNone(car.fallback_error_kind(0, '{"response":"ok"}', ""))

    def test_generic_error_does_not_sleep_or_fallback(self):
        rc, _out, _err, calls, _logged = self._run_default_runner([(1, "", "Invalid API key")])
        self.assertEqual(rc, 1)
        self.assertEqual(self.last_sleeps, [])
        self.assertEqual([c["model"] for c in calls], ["gemini-3.5-flash"])

    def test_budget_guard_skips_fallback_when_not_enough_time(self):
        # 남은 실행 예산이 부족하면 쿨다운·폴백을 하지 않고 실패로 끝낸다 (워크플로 20분 제한에 잘리지 않게)
        rc, _out, _err, calls, logged = self._run_default_runner([(1, "", "429 RESOURCE_EXHAUSTED")], budget=10)
        self.assertEqual(rc, 1)
        self.assertEqual([c["model"] for c in calls], ["gemini-3.5-flash"])
        self.assertEqual(self.last_sleeps, [])
        self.assertIn("남은 실행 예산", logged)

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
        # 503(과부하) → 5초, 그 다음 429(할당량) → 65초 쿨다운
        self.assertEqual(self.last_sleeps, [5.0, 65.0])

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
            transport = lambda method, base, p, token=None, body=None, **kw: (
                (cursor_puts.append((method, p, body)) if method == "PUT" else None) or {}
            )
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

    def test_all_models_retryable_failure_exits_zero_without_cursor_update(self):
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
            transport = lambda method, base, p, token=None, body=None, **kw: (
                (cursor_puts.append((method, p, body)) if method == "PUT" else None) or {}
            )
            called = []
            slept = []
            seq = iter([(1, "", "503 UNAVAILABLE"), (1, "", "429 RESOURCE_EXHAUSTED")])

            def fake_run(cmd, **kwargs):
                called.append(cmd[cmd.index("--model") + 1])
                return self._proc(*next(seq))

            buf = io.StringIO()
            with mock.patch("subprocess.run", side_effect=fake_run), \
                    mock.patch("check_and_run.time.sleep", side_effect=slept.append), \
                    mock.patch.dict(os.environ, {"GEMINI_MODEL": ""}, clear=False), \
                    contextlib.redirect_stdout(buf):
                rc = car.run_work(payload["base_url"], TOKEN, path, transport=transport)
        # 모든 모델이 일시 오류(503·429)로 실패 → v1.2.1: 커서는 그대로 두고 정상 종료(0)로 끝내
        # GitHub Actions 'Run failed' 실패 메일 도배를 막는다 (다음 주기에 같은 작업을 다시 시도)
        self.assertEqual(rc, 0)
        self.assertEqual(called, ["gemini-3.5-flash", "gemini-3.5-flash-lite"])
        self.assertEqual(cursor_puts, [])
        # 503(과부하)은 5초 이내 짧은 대기 — 마지막 모델의 429 는 폴백할 모델이 없어 대기하지 않는다
        self.assertEqual(slept, [5.0])
        logged = buf.getvalue()
        self.assertEqual(logged.count(car.TRANSIENT_ERROR_LOG_LINE), 1)  # 로그 1줄
        self.assertNotIn("커서를 갱신하지 않습니다", logged)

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
