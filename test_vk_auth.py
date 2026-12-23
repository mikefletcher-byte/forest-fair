import base64, hashlib, tempfile, unittest, time
from pathlib import Path
from urllib.parse import parse_qs, urlsplit
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer
from auth_store import AuthStore
from telegram_oidc import handle_telegram_oidc_exchange
from vk_auth import handle_vk_auth_start, handle_vk_auth_callback, _cookie_name, VK_TOKEN_URL, VK_USER_INFO_URL

class FakeResponse:
    def __init__(self,status,payload): self.status,self.payload=status,payload
    async def json(self): return self.payload
class FakeVKHTTP:
    def __init__(self, replies): self.replies=list(replies); self.calls=[]
    async def post(self,url,**kwargs):
        self.calls.append((url,kwargs))
        item=self.replies.pop(0)
        if isinstance(item,Exception): raise item
        return FakeResponse(*item)

class VKHTTPFlowTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp=tempfile.TemporaryDirectory()
        self.store=AuthStore(Path(self.tmp.name)/"auth.db")
        self.store.initialize()
        self.http=FakeVKHTTP([])
        app=web.Application()
        app["auth_store"]=self.store
        app["vk_id_app_id"]="54910694"
        app["vk_redirect_uri"]="https://api.forest-fair.ru/api/auth/vk/callback"
        app["vk_http_session"]=self.http
        app.router.add_get("/api/auth/vk/start",handle_vk_auth_start)
        app.router.add_get("/api/auth/vk/callback",handle_vk_auth_callback)
        app.router.add_post("/api/auth/telegram/oidc/exchange",handle_telegram_oidc_exchange)
        app.router.add_route("OPTIONS","/api/auth/telegram/oidc/exchange",lambda r:web.Response())
        app["cors_headers"]=lambda request:{}
        self.client=TestClient(TestServer(app)); await self.client.start_server()
    async def asyncTearDown(self):
        await self.client.close(); self.tmp.cleanup()
    async def begin(self):
        resp=await self.client.get("/api/auth/vk/start",allow_redirects=False)
        params=parse_qs(urlsplit(resp.headers["Location"]).query)
        state=params["state"][0]
        cookie=_cookie_name(state)
        binding=resp.cookies[cookie].value
        return resp,params,state,cookie,binding
    async def callback(self,state,cookie,binding,extra="code=abc&device_id=dev"):
        return await self.client.get(f"/api/auth/vk/callback?state={state}&{extra}",
            cookies={cookie:binding},allow_redirects=False)
    async def test_start_builds_pkce_transaction_cookie_and_parallel_flows(self):
        a,pa,sa,ca,ba=await self.begin(); b,pb,sb,cb,bb=await self.begin()
        self.assertNotEqual(sa,sb); self.assertNotEqual(ca,cb); self.assertNotEqual(ba,bb)
        self.assertEqual(pa["client_id"],["54910694"])
        self.assertEqual(pa["redirect_uri"],["https://api.forest-fair.ru/api/auth/vk/callback"])
        self.assertEqual(pa["code_challenge_method"],["s256"])
        tx=self.store.get_vk_oauth_transaction(sa)
        expected=base64.urlsafe_b64encode(hashlib.sha256(tx["code_verifier"].encode()).digest()).decode().rstrip("=")
        self.assertEqual(pa["code_challenge"],[expected])
        morsel=a.cookies[ca]; self.assertTrue(morsel["httponly"]); self.assertTrue(morsel["secure"])
        self.assertEqual(morsel["samesite"],"Lax"); self.assertEqual(morsel["path"],"/api/auth/vk/callback")
    async def test_callback_success_profile_identity_ticket_and_shared_config(self):
        _,_,state,cookie,binding=await self.begin()
        self.http.replies=[(200,{"state":state,"access_token":"secret-token"}),(200,{"user":{"user_id":987}})]
        response=await self.callback(state,cookie,binding)
        self.assertEqual(response.status,302); self.assertIn("vk_ticket=",response.headers["Location"])
        self.assertEqual(self.http.calls[0][0],VK_TOKEN_URL); self.assertEqual(self.http.calls[1][0],VK_USER_INFO_URL)
        self.assertEqual(self.http.calls[0][1]["params"]["client_id"],"54910694")
        self.assertEqual(self.http.calls[0][1]["params"]["device_id"],"dev")
        self.assertIsNotNone(self.store.get_user_for_identity("vk","987"))
        self.assertNotIn("secret-token",response.headers["Location"])
    async def test_bad_state_cookie_expiry_replay_device_errors_do_not_create_identity(self):
        _,_,state,cookie,binding=await self.begin()
        for path,cookies in [(f"/api/auth/vk/callback?state=wrongstate123456789012&code=x&device_id=d",{cookie:binding}),
                             (f"/api/auth/vk/callback?state={state}&code=x&device_id=d",{}),
                             (f"/api/auth/vk/callback?state={state}&code=x",{cookie:binding})]:
            r=await self.client.get(path,cookies=cookies,allow_redirects=False); self.assertEqual(r.status,302)
        expired_state="vk-expired-state-123456789"
        self.store.create_vk_oauth_transaction(expired_state,"v"*48,"b"*48,now=1000)
        self.assertIsNone(self.store.consume_vk_oauth_transaction(expired_state,"b"*48,now=1600))
        replay=await self.client.get(f"/api/auth/vk/callback?state={state}&code=x&device_id=d",
            cookies={cookie:binding},allow_redirects=False)
        self.assertIn("invalid_transaction",replay.headers["Location"])
        self.assertIsNone(self.store.get_user_for_identity("vk","987"))
    async def test_existing_account_reused_and_ticket_is_one_time_over_http(self):
        existing,_=self.store.get_or_create_user_for_identity("telegram","existing")
        self.store.link_identity(existing,"vk","987")
        _,_,state,cookie,binding=await self.begin()
        self.http.replies=[(200,{"state":state,"access_token":"x"}),(200,{"user":{"user_id":987}})]
        response=await self.callback(state,cookie,binding)
        self.assertEqual(self.store.get_user_for_identity("vk","987")["user_id"],existing)
        self.assertEqual(self.store._connect().__class__.__name__, "_GeneratorContextManager")
        ticket=response.headers["Location"].split("vk_ticket=",1)[1]
        one=await self.client.post("/api/auth/telegram/oidc/exchange",json={"ticket":ticket})
        two=await self.client.post("/api/auth/telegram/oidc/exchange",json={"ticket":ticket})
        self.assertEqual(one.status,200); self.assertEqual(two.status,401)

    async def test_profile_without_nested_user_id_is_rejected(self):
        _,_,state,cookie,binding=await self.begin()
        self.http.replies=[(200,{"state":state,"access_token":"x"}),(200,{"user_id":987})]
        response=await self.callback(state,cookie,binding)
        self.assertIn("vk_error=login_failed",response.headers["Location"])
        self.assertIsNone(self.store.get_user_for_identity("vk","987"))

    async def test_cancel_token_and_profile_errors_create_no_identity(self):
        _,_,state,cookie,binding=await self.begin()
        r=await self.client.get(f"/api/auth/vk/callback?state={state}&error=access_denied",cookies={cookie:binding},allow_redirects=False)
        self.assertIn("access_denied",r.headers["Location"])
        self.assertIsNone(self.store.get_user_for_identity("vk","987"))
        _,_,state,cookie,binding=await self.begin()
        self.http.replies=[(400,{"error":"invalid_code"})]
        r=await self.callback(state,cookie,binding); self.assertIn("login_failed",r.headers["Location"])
        _,_,state,cookie,binding=await self.begin()
        self.http.replies=[(200,{"state":state,"access_token":"x"}),(500,{})]
        r=await self.callback(state,cookie,binding); self.assertIn("login_failed",r.headers["Location"])
        self.assertIsNone(self.store.get_user_for_identity("vk","987"))


    async def test_retired_ok_transaction_never_becomes_vk_login(self):
        state="q"*43
        binding="o."+"x"*43
        self.store.create_vk_oauth_transaction(state,"v"*48,binding)
        r=await self.callback(state,_cookie_name(state),binding)
        self.assertIn("temporarily_unavailable",r.headers["Location"])
        self.assertEqual(len(self.http.calls),0)

class OAuthLogTests(unittest.TestCase):
    def test_queryless_logger(self):
        from unittest.mock import Mock
        from auth_api import QuerylessAccessLogger
        logger=Mock()
        access=QuerylessAccessLogger(logger,"")
        request=Mock(method="GET",path_qs="/api/auth/vk/callback?code=secret&state=x")
        request.match_info.route.resource.canonical="/api/auth/vk/callback"
        access.log(request,Mock(status=302),0.01)
        self.assertIn("/api/auth/vk/callback",str(logger.info.call_args))
        self.assertNotIn("secret",str(logger.info.call_args))
