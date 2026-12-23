"""Read-only publication inspection for explicit administrator review. No access tokens printed."""
import argparse,asyncio,json,os,hashlib
from pathlib import Path
import aiohttp
from aiogram import Bot
import welcome_posts as w
import welcome_adapters as a
import ok_publisher as ok

def existing_token(name,root):
    # Existing configured file on the same host; never expose its contents.
    path=Path(root)/name
    return path.read_text(encoding="utf-8").strip() if path.is_file() else ""

async def inspect(platform,credential_root=w.ROOT):
    if platform=="tg":
        token=existing_token("tg_token.txt",credential_root)
        if not token:raise w.WelcomeError("telegram_configuration")
        async with Bot(token=token) as bot:
            chat=await bot.get_chat("@ForestFair70")
            if str(chat.username).lower()!=w.TG_USERNAME:raise w.WelcomeError("wrong_telegram_chat")
            me=await bot.get_me()
            member=await bot.get_chat_member(chat.id,me.id)
            old=a.tg_projection(chat.pinned_message)
            return {"target":str(chat.id),"forum":chat.is_forum,"bot_admin":str(member.status),
                    "can_pin":getattr(member,"can_pin_messages",None),"latest_pin":old,
                    "old_hash":ok.digest(old) if old else None,"note":"latest group pin is not a full topic inventory"}
    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=25,connect=8),trust_env=False) as session:
        if platform in {"vk","vk_photo"}:
            token=os.environ.get("WELCOME_VK_USER_TOKEN") or existing_token("vk_token.txt",credential_root)
            client=a.VK(session,token)
            if platform=="vk_photo":
                ref=os.environ.get("WELCOME_VK_PHOTO_REF",w.VK_PHOTO)
                raw,dims=await client.cover_bytes(ref)
                source=(w.ROOT/w.COVER_PATH).read_bytes()
                if hashlib.sha256(source).hexdigest()!=w.COVER_SHA256:raise w.WelcomeError("approved_cover_changed")
                remote_hash=hashlib.sha256(raw).hexdigest()
                compare={"matches":True,"dhash_distance":0,"mae":0.0} if remote_hash==w.COVER_SHA256 else a.compare_cover(source,raw)
                return {"photo_ref":ref,"source_sha256":w.COVER_SHA256,"remote_sha256":remote_hash,
                        "dimensions":dims,"byte_exact":remote_hash==w.COVER_SHA256,"comparison":compare,
                        "read_only":True}
            rows=await client.inventory(None)
            old=[x for x in rows.values() if x["pinned"]]
            return {"target":w.VK_OWNER,"pinned":[{"projection":p,"old_hash":ok.digest(p)} for p in old],"count":len(rows)}
        settings=ok.Settings()
        if settings.group!=w.OK_GROUP:raise w.WelcomeError("ok_wrong_group")
        client=a.OK(a.WelcomeOKClient(session,settings,allow_write=False))
        count=await client.count()
        rid=os.environ.get("WELCOME_OK_OLD_ID","")
        if rid:
            if not w.valid_id(rid):raise w.WelcomeError("invalid_topic_id")
            old,_=await client.get(rid)
            return {"target":w.OK_GROUP,"count":count,"projection":old,"old_hash":ok.digest(old)}
        return {"target":w.OK_GROUP,"count":count}

def manual_cover_attestation(path,ref):
    # The administrator must confirm this is the actually downloaded image
    # from that exact VK attachment. Filename alone proves no provenance.
    import re
    if not re.fullmatch(r"photo-236995482_[1-9][0-9]*",ref):raise w.WelcomeError("vk_cover_ref_invalid")
    path=Path(path)
    if not path.is_file() or not 0<path.stat().st_size<=ok.MAX_PHOTO:raise w.WelcomeError("vk_cover_size_invalid")
    source=(w.ROOT/w.COVER_PATH).read_bytes()
    if hashlib.sha256(source).hexdigest()!=w.COVER_SHA256:raise w.WelcomeError("approved_cover_changed")
    raw=path.read_bytes();ok.photo_mime(raw)
    sha=hashlib.sha256(raw).hexdigest()
    proof={"matches":True,"dhash_distance":0,"mae":0.0} if sha==w.COVER_SHA256 else a.compare_cover(source,raw)
    if not proof["matches"]:raise w.WelcomeError("vk_cover_visual_mismatch")
    return {"photo_ref":ref,"source_sha256":w.COVER_SHA256,"download_sha256":sha,"comparison":proof,
            "assignment":"WELCOME_VK_COVER_ATTESTATION="+ref+":"+w.COVER_SHA256,
            "remote_hash_assignment":"WELCOME_VK_REMOTE_SHA256="+sha,
            "manual_provenance_requires_owner_confirmation":True,"read_only":True}

if __name__=="__main__":
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument("platform",choices=tuple(w.LABEL)+("vk_photo",))
    p.add_argument("--credential-root",type=Path,default=w.ROOT,help="Existing bot credential directory; no values returned")
    p.add_argument("--downloaded-image",type=Path,help="Existing VK photo downloaded manually from exact reference; no network")
    p.add_argument("--photo-ref",default=w.VK_PHOTO)
    args=p.parse_args()
    try:
        if args.downloaded_image:
            if args.platform!="vk_photo":raise w.WelcomeError("invalid_inspection_mode")
            data=manual_cover_attestation(args.downloaded_image,args.photo_ref)
        else:data=asyncio.run(inspect(args.platform,args.credential_root))
        print(json.dumps(data,ensure_ascii=False,indent=2))
    except (w.WelcomeError,ok.OKError) as exc:print(json.dumps({"error":exc.kind}));raise SystemExit(2) from None
    except Exception as exc:print(json.dumps({"error":type(exc).__name__}));raise SystemExit(2) from None
