import base64
import hashlib
import tempfile
import time
import unittest
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from auth_api import generate_csrf_token
from auth_store import AuthStore
from telegram_oidc import handle_telegram_oidc_exchange
import yandex_auth as ya


class Reply:
    def __init__(self,status,body): self.status,self.body=status,body
    async def json(self):
        if isinstance(self.body,Exception): raise self.body
        return self.body
    async def __aenter__(self): return self
    async def __aexit__(self,*args): return False


class FakeHTTP:
    def __init__(self): self.replies=[]; self.calls=[]
    async def _send(self,method,url,kwargs):
        self.calls.append((method,url,kwargs))
        item=self.replies.pop(0)
        if isinstance(item,Exception): raise item
        return Reply(*item)
    async def post(self,url,**kwargs): return await self._send("POST",url,kwargs)
    async def get(self,url,**kwargs): return await self._send("GET",url,kwargs)


class YandexFlowTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp=tempfile.TemporaryDirectory()
        self.store=AuthStore(Path(self.tmp.name)/"auth.db")
        self.store.initialize()
        self.http=FakeHTTP()
        app=web.Application()
        app["auth_store"]=self.store
        app["yandex_client_id"]="configured_client"
        app["yandex_redirect_uri"]=ya.REDIRECT_URI
        app["yandex_login_enabled"]=True
        app["yandex_login_until"]=str(int(time.time())+600)
        app["yandex_http_session"]=self.http
        app.router.add_get("/api/auth/yandex/start",ya.handle_yandex_start)
        app.router.add_get("/api/auth/yandex/status",ya.handle_yandex_status)
        app.router.add_post("/api/auth/yandex/link",ya.handle_yandex_link)
        app.router.add_get(ya.CALLBACK_PATH,ya.handle_yandex_callback)
        app.router.add_post(ya.EXCHANGE_PATH,ya.handle_yandex_exchange)
        app.router.add_post("/api/auth/telegram/oidc/exchange",handle_telegram_oidc_exchange)
        self.app=app
        self.client=TestClient(TestServer(app))
        await self.client.start_server()
    async def asyncTearDown(self):
        await self.client.close()
        self.tmp.cleanup()
    async def begin(self,link=None):
        if link:
            user,token=link
            session=self.store.get_session(token)
            result=await self.client.post("/api/auth/yandex/link",
                headers={"Origin":"https://forest-fair.ru","X-CSRF-Token":generate_csrf_token(session["token_hash"])},
                cookies={"forestfair_session":token})
            self.assertEqual(result.status,200)
            url=(await result.json())["url"]
        else:
            result=await self.client.get("/api/auth/yandex/start",allow_redirects=False)
            self.assertEqual(result.status,302)
            url=result.headers["Location"]
        params=parse_qs(urlsplit(url).query)
        state=params["state"][0]
        name=ya.cookie_name(state)
        cookies={name:result.cookies[name].value}
        if link: cookies["forestfair_session"]=link[1]
        return state,cookies,params,result
    def replies(self,psuid="1.sample-id",**more):
        self.http.replies=[(200,{"token_type":"bearer","access_token":"fake-token","refresh_token":"fake-refresh"}),
                           (200,{"client_id":"configured_client","psuid":psuid,"id":"88",
                                 "display_name":"Sample Person","default_email":"fixture@example.test",**more})]
    async def callback(self,state,cookies,extra="code=fake-code"):
        return await self.client.get(ya.CALLBACK_PATH+"?state="+state+"&"+extra,
                                     cookies=cookies,allow_redirects=False)
    def lookup(self,psuid="1.sample-id"):
        return self.store.get_user_for_identity("yandex","configured_client:"+psuid)
    def link_session(self,provider="email",ident="fixture@example.test"):
        uid,_=self.store.get_or_create_user_for_identity(provider,ident)
        _,token,_=self.store.create_session(uid)
        return uid,token

    async def test_start_uses_pkce_state_and_secure_cookie(self):
        state,cookies,p,r=await self.begin()
        tx=self.store.get_yandex_oauth_transaction(state)
        expected=base64.urlsafe_b64encode(hashlib.sha256(tx["code_verifier"].encode()).digest()).decode().rstrip("=")
        self.assertEqual(p["code_challenge"],[expected])
        self.assertEqual(p["code_challenge_method"],["S256"])
        self.assertEqual(p["redirect_uri"],[ya.REDIRECT_URI])
        self.assertEqual(p["scope"],["login:info"])
        self.assertNotIn("client_secret",p)
        c=r.cookies[ya.cookie_name(state)]
        self.assertTrue(c["secure"]); self.assertTrue(c["httponly"])
        self.assertEqual(c["samesite"],"Lax"); self.assertEqual(c["path"],ya.CALLBACK_PATH)

    async def test_login_repeat_and_one_time_ticket_no_provider_token_leak(self):
        state,cookies,_,_=await self.begin()
        self.replies()
        r=await self.callback(state,cookies)
        loc=r.headers["Location"]
        self.assertIn("yandex_ticket=",loc); self.assertNotIn("fake-token",loc)
        self.assertEqual(self.http.calls[0][1],ya.TOKEN)
        self.assertEqual(self.http.calls[0][2]["data"]["client_id"],"configured_client")
        self.assertFalse(self.http.calls[0][2]["allow_redirects"])
        self.assertEqual(self.http.calls[1][2]["headers"],{"Authorization":"OAuth fake-token"})
        self.assertFalse(self.http.calls[1][2]["allow_redirects"])
        user=self.lookup()["user_id"]
        ticket=loc.split("yandex_ticket=",1)[1]
        name=ya.ticket_cookie_name(ticket)
        binding=r.cookies[name]
        self.assertTrue(binding["secure"]); self.assertTrue(binding["httponly"])
        self.assertEqual(binding["path"],"/"); self.assertEqual(binding["samesite"],"Lax")
        headers={"Origin":"https://forest-fair.ru"}
        valid={name:binding.value}
        one=await self.client.post(ya.EXCHANGE_PATH,json={"ticket":ticket},headers=headers,cookies=valid)
        self.assertEqual(one.status,200)
        result=await one.json()
        self.assertNotIn("token",result)
        self.assertLessEqual(result["expires_at"],int(self.app["yandex_login_until"]))
        self.assertEqual((await self.client.post(ya.EXCHANGE_PATH,json={"ticket":ticket},headers=headers,cookies=valid)).status,401)
        state,cookies,_,_=await self.begin()
        self.replies()
        await self.callback(state,cookies)
        self.assertEqual(self.lookup()["user_id"],user)
        self.assertEqual(self.store.get_user_profile(user)["display_name"],"Sample Person")

    async def test_email_and_numeric_id_are_not_equivalence(self):
        email,_=self.store.get_or_create_user_for_identity("email","fixture@example.test")
        vk,_=self.store.get_or_create_user_for_identity("vk","88")
        state,cookies,_,_=await self.begin(); self.replies()
        await self.callback(state,cookies)
        self.assertNotIn(self.lookup()["user_id"],[email,vk])

    async def test_explicit_link_preserves_account_cart_and_session(self):
        uid,token=self.link_session()
        with self.store._connect() as conn:
            conn.execute("insert into shopping_carts(user_id,revision,items) values(?,7,'{}')",(uid,))
        state,cookies,p,_=await self.begin((uid,token))
        self.assertEqual(p["force_confirm"],["yes"])
        self.replies()
        r=await self.callback(state,cookies)
        self.assertIn("yandex_linked=1",r.headers["Location"])
        self.assertNotIn("forestfair_session",r.cookies)
        self.assertEqual(self.lookup()["user_id"],uid)
        self.assertEqual(self.store.get_session(token)["user_id"],uid)
        with self.store._connect() as conn:
            self.assertEqual(tuple(conn.execute("select revision,items from shopping_carts where user_id=?",(uid,)).fetchone()),(7,"{}"))
            self.assertEqual(conn.execute("select count(*) from users").fetchone()[0],1)

    async def test_link_conflict_never_moves_identity(self):
        other,_=self.store.get_or_create_user_for_identity("yandex","configured_client:1.sample-id")
        uid,token=self.link_session()
        state,cookies,_,_=await self.begin((uid,token))
        self.replies()
        r=await self.callback(state,cookies)
        self.assertIn("identity_conflict",r.headers["Location"])
        self.assertEqual(self.lookup()["user_id"],other)

    async def test_link_csrf_origin_and_recent_session(self):
        uid,token=self.link_session()
        for h in [{},{"Origin":"https://evil.test","X-CSRF-Token":"wrong"}]:
            r=await self.client.post("/api/auth/yandex/link",cookies={"forestfair_session":token},headers=h)
            self.assertEqual(r.status,403)
        with self.store._connect() as c:
            c.execute("update sessions set created_at=created_at-2000 where user_id=?",(uid,))
        session=self.store.get_session(token)
        r=await self.client.post("/api/auth/yandex/link",cookies={"forestfair_session":token},
                                 headers={"Origin":"https://forest-fair.ru","X-CSRF-Token":generate_csrf_token(session["token_hash"])})
        self.assertEqual(r.status,403)

    async def test_link_session_switch_or_revocation(self):
        for switch in (True,False):
            uid,token=self.link_session()
            state,cookies,_,_=await self.begin((uid,token))
            if switch:
                _,other=self.link_session("vk","99")
                cookies["forestfair_session"]=other
            else:
                self.store.revoke_session(uid,self.store.get_session(token)["session_id"])
            r=await self.callback(state,cookies)
            self.assertIn("invalid_transaction",r.headers["Location"])
        self.assertEqual(len(self.http.calls),0)
        self.assertIsNone(self.lookup())

    async def test_state_cookie_replay_and_provider_errors(self):
        state,cookies,_,_=await self.begin()
        r=await self.callback(state,{})
        self.assertIn("invalid_transaction",r.headers["Location"])
        r=await self.callback(state,cookies,"error=access_denied")
        self.assertIn("access_denied",r.headers["Location"])
        r=await self.callback(state,cookies)
        self.assertIn("invalid_transaction",r.headers["Location"])
        self.assertIsNone(self.lookup())

    async def test_bad_profile_invalid_token_or_network_fail(self):
        cases=[
            [(200,{"token_type":"bearer","access_token":""})],
            [TimeoutError()],
            [(200,{"token_type":"bearer","access_token":"x"}),(200,{"id":"88","client_id":"configured_client"})],
            [(200,{"token_type":"bearer","access_token":"x"}),(200,{"psuid":"1.sample-id","client_id":"other"})],
            [(200,{"token_type":"bearer","access_token":"x"}),(302,{})],
            [(200,ValueError("malformed"))],
        ]
        for replies in cases:
            state,cookies,_,_=await self.begin()
            self.http.replies=replies
            r=await self.callback(state,cookies)
            self.assertIn("yandex_error=",r.headers["Location"])
            self.assertIsNone(self.lookup())

    async def test_disabled_missing_and_expired_deadline(self):
        state,cookies,_,_=await self.begin()
        self.app["yandex_login_until"]=str(int(time.time())-1)
        r=await self.callback(state,cookies)
        self.assertIn("temporarily_unavailable",r.headers["Location"])
        for deadline in ("", "broken",str(int(time.time())-1),str(int(time.time())+86400)):
            self.app["yandex_login_until"]=deadline
            self.assertFalse((await (await self.client.get("/api/auth/yandex/status")).json())["enabled"])
            self.assertEqual((await self.client.get("/api/auth/yandex/start")).status,503)
        self.assertEqual(len(self.http.calls),0)

    async def test_expired_transaction_and_provider_namespace_isolation(self):
        state="a"*43; binding="n."+"b"*43
        self.store.create_yandex_oauth_transaction(state,"v"*48,binding,now=1000)
        self.assertIsNone(self.store.consume_yandex_oauth_transaction(state,binding,now=1600))
        self.store.create_vk_oauth_transaction("c"*43,"v"*48,binding)
        self.assertIsNone(self.store.consume_yandex_oauth_transaction("c"*43,binding))

    async def test_callback_login_refuses_existing_session(self):
        state,cookies,_,_=await self.begin()
        _,token=self.link_session()
        cookies["forestfair_session"]=token
        r=await self.callback(state,cookies)
        self.assertIn("identity_conflict",r.headers["Location"])
        self.assertEqual(len(self.http.calls),0)

    async def test_ticket_exchange_rejects_foreign_origin_other_browser_and_existing_session(self):
        state,cookies,_,_=await self.begin()
        self.replies()
        r=await self.callback(state,cookies)
        ticket=r.headers["Location"].split("yandex_ticket=",1)[1]
        self.assertTrue(ticket.startswith("ya."))
        name=ya.ticket_cookie_name(ticket)
        bound={name:r.cookies[name].value}
        path=ya.EXCHANGE_PATH
        headers={"Origin":"https://forest-fair.ru"}
        foreign=await self.client.post(path,json={"ticket":ticket},headers={"Origin":"https://evil.test"},cookies=bound)
        self.assertEqual(foreign.status,403)
        stolen=await self.client.post(path,json={"ticket":ticket},headers=headers)
        self.assertEqual(stolen.status,401)
        wrong=await self.client.post(path,json={"ticket":ticket},headers=headers,cookies={name:"x"*43})
        self.assertEqual(wrong.status,401)
        bypass=await self.client.post("/api/auth/telegram/oidc/exchange",json={"ticket":ticket},headers=headers,cookies=bound)
        self.assertEqual(bypass.status,401)
        _,token=self.link_session("vk","17")
        signed=await self.client.post(path,json={"ticket":ticket},cookies={**bound,"forestfair_session":token},headers=headers)
        self.assertEqual(signed.status,403)
        good=await self.client.post(path,json={"ticket":ticket},headers=headers,cookies=bound)
        self.assertEqual(good.status,200)
        data=await good.json()
        self.assertNotIn("token",data)
        self.assertLessEqual(data["expires_at"],int(self.app["yandex_login_until"]))
        with self.store._connect() as conn:
            self.assertEqual(conn.execute("select count(*) from yandex_canary_sessions").fetchone()[0],1)

    async def test_ticket_refuses_closed_or_different_canary_window(self):
        state,cookies,_,_=await self.begin(); self.replies()
        result=await self.callback(state,cookies)
        ticket=result.headers["Location"].split("yandex_ticket=",1)[1]
        name=ya.ticket_cookie_name(ticket)
        bound={name:result.cookies[name].value}
        self.app["yandex_login_enabled"]=False
        args=dict(json={"ticket":ticket},headers={"Origin":"https://forest-fair.ru"},cookies=bound)
        self.assertEqual((await self.client.post(ya.EXCHANGE_PATH,**args)).status,503)
        self.app["yandex_login_enabled"]=True
        self.app["yandex_login_until"]=str(int(self.app["yandex_login_until"])+100)
        self.assertEqual((await self.client.post(ya.EXCHANGE_PATH,**args)).status,401)

    async def test_link_from_telegram_keeps_original_identity_cart_orders(self):
        from auth_api import list_orders_for_user
        user,token=self.link_session("telegram","123456")
        orders={"example":{"user_id":user,"cart_revision":7,"status":"new","created_at":"2026-01-01"}}
        with self.store._connect() as conn:
            conn.execute("insert into shopping_carts(user_id,revision,items) values(?,7,'{}')",(user,))
        state,cookies,_,_=await self.begin((user,token));self.replies()
        r=await self.callback(state,cookies)
        self.assertIn("yandex_linked=1",r.headers["Location"])
        self.assertIsNotNone(self.store.get_user_for_identity("telegram","123456"))
        self.assertEqual(self.lookup()["user_id"],user)
        self.assertEqual(list_orders_for_user(orders,user),[orders["example"]])
        self.assertEqual(list_orders_for_user(orders,self.lookup()["user_id"]),[orders["example"]])
        self.assertEqual(self.store.get_session(token)["user_id"],user)
        with self.store._connect() as conn:
            self.assertEqual(tuple(conn.execute("select revision,items from shopping_carts where user_id=?",(user,)).fetchone()),(7,"{}"))
            self.assertEqual(conn.execute("select count(*) from yandex_canary_sessions").fetchone()[0],0)
        # Re-login using Yandex after logging out of the store, not Telegram.
        self.store.revoke_session(user,self.store.get_session(token)["session_id"])
        state,cookies,_,_=await self.begin();self.replies()
        r=await self.callback(state,cookies)
        ticket=r.headers["Location"].split("yandex_ticket=",1)[1]
        name=ya.ticket_cookie_name(ticket)
        r=await self.client.post(ya.EXCHANGE_PATH,json={"ticket":ticket},
                                 headers={"Origin":"https://forest-fair.ru"},cookies={name:r.cookies[name].value})
        self.assertEqual(r.status,200)
        result=await r.json()
        self.assertEqual(result["user"]["user_id"],user)
        self.assertEqual(set(result["user"]["providers"]),{"telegram","yandex"})
        self.assertEqual(list_orders_for_user(orders,result["user"]["user_id"]),[orders["example"]])
        with self.store._connect() as conn:
            self.assertEqual(tuple(conn.execute("select revision,items from shopping_carts where user_id=?",(user,)).fetchone()),(7,"{}"))
            self.assertEqual(conn.execute("select count(*) from users").fetchone()[0],1)

    async def test_deadline_expires_during_provider_call_no_account(self):
        state,cookies,_,_=await self.begin()
        self.replies()
        original=self.http.get
        async def late(*args,**kwargs):
            result=await original(*args,**kwargs)
            self.app["yandex_login_until"]=str(int(time.time())-1)
            return result
        self.http.get=late
        r=await self.callback(state,cookies)
        self.assertIn("temporarily_unavailable",r.headers["Location"])
        self.assertIsNone(self.lookup())

    async def test_parallel_link_of_same_identity_one_owner(self):
        import asyncio
        # Both sessions begin before either callback. SQLite serializes identity linking.
        uid1,token1=self.link_session("vk","1")
        uid2,token2=self.link_session("vk","2")
        a=await self.begin((uid1,token1))
        b=await self.begin((uid2,token2))
        # URL-based fake returns the same provider identity for both independent flows.
        async def post(*args,**kwargs): return Reply(200,{"token_type":"bearer","access_token":"fake-token"})
        async def get(*args,**kwargs): return Reply(200,{"client_id":"configured_client","psuid":"1.sample-id"})
        self.http.post=post; self.http.get=get
        replies=await asyncio.gather(self.callback(a[0],a[1]),self.callback(b[0],b[1]))
        locations=[r.headers["Location"] for r in replies]
        self.assertEqual(sum("yandex_linked=1" in loc for loc in locations),1)
        self.assertEqual(sum("identity_conflict" in loc for loc in locations),1)
        self.assertIn(self.lookup()["user_id"],[uid1,uid2])
