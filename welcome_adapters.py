"""Isolated welcome adapters. No calls at import; no delete/unpin or blind replay."""
from pathlib import Path
from urllib.parse import urlsplit
import hashlib
import io
import re
from aiogram.types import InputMediaPhoto
import ok_publisher as ok
from welcome_posts import (WelcomeError, valid_id, old_check, checked_photo, tg_keyboard,review_record,
    TG_USERNAME,VK_OWNER,VK_PHOTO,OK_GROUP,SITE,BufferedInputFile,COVER_SHA256,COVER_SIZE)

def need(condition,kind):
    if not condition: raise WelcomeError(kind)

def tg_projection(message):
    if message is None: return None
    photo_items=getattr(message,"photo",None) or []
    photos=[str(x.file_unique_id) for x in photo_items]
    sizes=[[getattr(x,"width",None),getattr(x,"height",None)] for x in photo_items]
    markup=getattr(message,"reply_markup",None)
    return {"id":str(message.message_id),"text":getattr(message,"caption",None) or getattr(message,"text",None),
            "photos":photos,"photo_sizes":sizes,"sender":getattr(getattr(message,"from_user",None),"id",None),
            "thread":str(message.message_thread_id) if getattr(message,"message_thread_id",None) is not None else None,
            "markup":markup.model_dump(exclude_none=True,mode="json") if markup else None}

class Telegram:
    def __init__(self,bot): self.bot=bot; self.ack=None
    async def current(self,spec):
        chat=await self.bot.get_chat(spec.target)
        need(str(chat.id)==spec.target and str(getattr(chat,"username","")).lower()==TG_USERNAME
             and str(chat.type) in {"channel","supergroup"}, "wrong_telegram_chat")
        return chat,tg_projection(getattr(chat,"pinned_message",None))
    async def preflight(self,spec):
        chat,old=await self.current(spec)
        me=await self.bot.get_me()
        member=await self.bot.get_chat_member(chat.id,me.id)
        status=str(member.status)
        need(status in {"administrator","creator"}, "telegram_not_admin")
        if status!="creator":
            if str(chat.type)=="channel":
                need(getattr(member,"can_post_messages",False),"telegram_cannot_post")
                if spec.action=="edit":need(getattr(member,"can_edit_messages",False),"telegram_cannot_edit")
            else:
                need(getattr(member,"can_pin_messages",False),"telegram_cannot_pin")
                if spec.action=="edit":need(old and old.get("sender")==me.id,"telegram_cannot_edit")
        forum=bool(getattr(chat,"is_forum",False))
        if forum:
            need(bool(spec.thread_id),"telegram_forum_thread_not_configured")
        else:
            need(spec.thread_id in {"","general"},"telegram_not_forum")
        if spec.action=="create":
            # Multiple pins: a review is not the welcome. Add a new pin only
            # after administrator-confirmed absence of a welcome in this topic.
            # Never unpin any existing message (even if getChat returns it).
            if forum or old is not None:
                need(spec.empty_thread_confirmed,"telegram_thread_empty_not_confirmed")
            if old:
                is_welcome=isinstance(old["text"],str) and "добро пожаловать" in old["text"].lower() and "forest fair" in old["text"].lower()
                need(not is_welcome,"duplicate_detected")
                need(review_record(spec,old) or (forum and old["thread"] is not None and old["thread"]!=spec.thread_id),
                     "telegram_existing_pin_requires_review")
            return old
        # The approved ID and content hash, journal purpose, topic and welcome
        # title must match, not simply the most recent pinned_message.
        need(old is not None and old["id"]==spec.old_id,"telegram_welcome_not_visible")
        need(not review_record(spec,old),"protected_review_post")
        if forum:
            need(old["thread"]==spec.thread_id,"telegram_pin_other_thread")
        old_check(spec,old)
        need(isinstance(old["text"],str) and "добро пожаловать" in old["text"].lower()
             and "forest fair" in old["text"].lower(),"telegram_not_welcome_record")
        need(bool(old["photos"]),"telegram_original_photo_missing")
        if spec.action=="replace":
            need(old["text"]!=spec.text,"duplicate_detected")
        return old
    async def prepare(self,spec,before):
        return checked_photo(spec)
    async def write(self,spec,before,prepared):
        raw,suffix=prepared
        # Always submit the approved original bytes, including when editing.
        # This preserves message identity and does not change any review post.
        need(hashlib.sha256(raw).hexdigest()==COVER_SHA256,"approved_cover_changed")
        if spec.action=="edit":
            self.ack=await self.bot.edit_message_media(chat_id=int(spec.target),message_id=int(spec.old_id),
                media=InputMediaPhoto(media=BufferedInputFile(raw,filename="welcome"+suffix),
                                      caption=spec.text,parse_mode=None),reply_markup=tg_keyboard())
        else:
            kwargs={"message_thread_id":int(spec.thread_id)} if spec.thread_id and spec.thread_id!="general" else {}
            self.ack=await self.bot.send_photo(chat_id=int(spec.target),photo=BufferedInputFile(raw,filename="welcome"+suffix),
                caption=spec.text,parse_mode=None,reply_markup=tg_keyboard(),**kwargs)
        need(hasattr(self.ack,"message_id") and str(self.ack.chat.id)==spec.target,"telegram_unconfirmed")
        return str(self.ack.message_id)
    async def verify(self,spec,rid,before,prepared):
        _,pinned=await self.current(spec)
        ack=tg_projection(self.ack)
        need(ack and ack["id"]==rid and ack["text"]==spec.text and ack["photos"],"telegram_readback_mismatch")
        need(ack["markup"]==tg_keyboard().model_dump(exclude_none=True,mode="json"),"telegram_markup_mismatch")
        need(ack["thread"]==spec.thread_id if spec.thread_id and spec.thread_id!="general" else ack["thread"] in (None,"1"),"telegram_thread_mismatch")
        sizes=[(x,y) for x,y in ack["photo_sizes"] if type(x) is int and type(y) is int and x>0 and y>0]
        need(bool(sizes),"telegram_photo_dimensions_unknown")
        x,y=max(sizes,key=lambda xy:xy[0]*xy[1])
        need(abs(x*COVER_SIZE[1]-y*COVER_SIZE[0])<=2*max(COVER_SIZE),"telegram_photo_aspect_mismatch")
        if pinned and pinned["id"]==rid:
            need(pinned["text"]==spec.text and pinned["photos"]==ack["photos"]
                 and pinned["markup"]==ack["markup"] and pinned["thread"] in (None,ack["thread"]),"telegram_readback_mismatch")
            self.verified_hash=ok.digest(pinned)
            return "pinned"
        need(spec.action!="edit" and pinned==before,"telegram_pin_changed")
        return "unpinned"
    async def pin(self,spec,rid,before):
        _,pinned=await self.current(spec)
        if pinned and pinned["id"]==rid:return "pinned"
        need(pinned==before,"telegram_pin_changed")
        need(await self.bot.pin_chat_message(chat_id=int(spec.target),message_id=int(rid),disable_notification=True) is True,
             "telegram_pin_unconfirmed")
        return "pinned"

def compare_cover(source, remote):
    """Compare full-size decoded images only for a separately approved derivative.
    Pillow is optional; if unavailable or decoding fails, fail closed.
    """
    try:
        from PIL import Image, ImageChops, ImageStat
        with Image.open(io.BytesIO(source)) as src, Image.open(io.BytesIO(remote)) as dst:
            if src.size!=COVER_SIZE or dst.size!=COVER_SIZE:
                raise WelcomeError("vk_cover_resolution_mismatch")
            a=src.convert("RGB");b=dst.convert("RGB")
            def dhash(im):
                v=im.convert("L").resize((9,8))
                return [v.getpixel((x,y))>v.getpixel((x+1,y)) for y in range(8) for x in range(8)]
            diff=sum(x!=y for x,y in zip(dhash(a),dhash(b)))
            mae=sum(ImageStat.Stat(ImageChops.difference(a.resize((256,256)),b.resize((256,256)))).mean)/3
            return {"dhash_distance":diff,"mae":round(mae,4),"matches":diff<=2 and mae<=4.0}
    except WelcomeError:raise
    except ImportError:raise WelcomeError("vk_cover_comparison_dependency_missing") from None
    except Exception:raise WelcomeError("vk_cover_comparison_failed") from None

class VK:
    def __init__(self,session,token):self.session=session;self.token=token
    async def call(self,method,**params):
        need(method in {"wall.get","wall.getById","wall.edit","wall.post","wall.pin","photos.getById"} and bool(self.token),"vk_configuration")
        if method=="photos.getById":
            need(re.fullmatch(r"-236995482_[1-9][0-9]*",params.get("photos","")) is not None,"vk_wrong_photo_owner")
        elif method=="wall.getById":
            need(re.fullmatch(r"-236995482_[1-9][0-9]*",params.get("posts","")) is not None,"vk_wrong_owner")
        else:need(str(params.get("owner_id"))==VK_OWNER,"vk_wrong_owner")
        try:
            async with self.session.post("https://api.vk.com/method/"+method,
                data=dict(params,access_token=self.token,v="5.199"),allow_redirects=False) as response:
                if response.status!=200:raise WelcomeError("vk_http")
                data=await response.json(content_type=None)
        except WelcomeError:raise
        except Exception:raise WelcomeError("vk_network") from None
        if not isinstance(data,dict) or "response" not in data:
            code=(data.get("error",{}).get("error_code") if isinstance(data,dict) else None)
            if code==27:raise WelcomeError("vk_user_access_required")
            raise WelcomeError("vk_api")
        return data["response"]
    @staticmethod
    def projection(p):
        need(isinstance(p,dict) and str(p.get("owner_id"))==VK_OWNER and valid_id(str(p.get("id",""))),"vk_wrong_post")
        refs=[]
        for item in p.get("attachments",[]):
            typ=item.get("type")
            if typ=="photo":
                v=item.get("photo",{})
                ref="photo"+str(v.get("owner_id"))+"_"+str(v.get("id"))
                need(re.fullmatch(r"photo-?[0-9]+_[0-9]+",ref) is not None,"vk_invalid_photo")
                refs.append(ref)
            elif typ=="link":
                # Refuse unknown media and preserve exact old link in the approval.
                refs.append("link:"+str(item.get("link",{}).get("url","")))
            else:refs.append("unsupported:"+str(typ))
        return {"id":str(p["id"]),"text":p.get("text",""),"attachments":refs,
                "pinned":p.get("is_pinned")==1,"can_edit":p.get("can_edit")==1}
    async def inventory(self,spec):
        all_rows={}; count=None
        for offset in range(0,2000,100):
            d=await self.call("wall.get",owner_id=VK_OWNER,count=100,offset=offset,filter="owner")
            need(isinstance(d,dict) and type(d.get("count")) is int and isinstance(d.get("items"),list),"vk_unknown_inventory")
            if count is None:count=d["count"]
            need(count==d["count"],"vk_inventory_changed")
            for row in d["items"]:
                p=self.projection(row)
                need(p["id"] not in all_rows or all_rows[p["id"]]==p,"vk_inventory_changed")
                all_rows[p["id"]]=p
            if len(all_rows)==count:break
            need(bool(d["items"]),"vk_inventory_incomplete")
        need(len(all_rows)==count,"vk_inventory_incomplete")
        return all_rows
    async def preflight(self,spec):
        try:
            rows=await self.inventory(spec)
        except WelcomeError as exc:
            if (exc.kind=="vk_user_access_required" and spec.vk_write_only and spec.vk_baseline_confirmed
                    and spec.action in {"create","replace"}):
                # wall.get's authorization error does not prove wall.post is
                # forbidden. One-time admin-confirmed manual inventory, new
                # post only. Never edit or unpin an unreadable old post.
                return {"manual_baseline":True,"old_id":spec.old_id}
            raise
        pins=[p for p in rows.values() if p["pinned"]]
        need(len(pins)<=1,"vk_multiple_pins")
        old=pins[0] if pins else None
        if spec.vk_write_only and spec.action=="replace" and not spec.old_hash:
            need(old is not None and old["id"]==spec.old_id,"old_record_changed")
        else:old_check(spec,old)
        if old:
            need(not review_record(spec,old) and "добро пожаловать" in old["text"].lower()
                 and "forest fair" in old["text"].lower(),"vk_not_welcome_record")
            photos=[x for x in old["attachments"] if re.fullmatch(r"photo-236995482_[1-9][0-9]*",x)]
            need(len(photos)==1,"vk_original_photo_mismatch")
            allowed=set(photos)|{"link:https://mikefletcher-byte.github.io/forest-fair/","link:"+SITE}
            need(set(old["attachments"]).issubset(allowed),"vk_extra_attachment_review")
            if spec.action=="edit":need(old["can_edit"],"vk_edit_not_available")
        need(not any(p["text"]==spec.text and (spec.action!="edit" or p["id"]!=spec.old_id) for p in rows.values()),
             "duplicate_detected")
        return old
    async def cover_bytes(self,ref):
        need(re.fullmatch(r"photo-236995482_[1-9][0-9]*",ref) is not None,"vk_cover_ref_invalid")
        d=await self.call("photos.getById",photos=ref[5:],photo_sizes=1)
        need(isinstance(d,list) and len(d)==1 and isinstance(d[0],dict),"vk_cover_readback_unknown")
        photo=d[0]
        need("photo"+str(photo.get("owner_id"))+"_"+str(photo.get("id"))==ref,"vk_cover_identity_mismatch")
        candidates=[x for x in photo.get("sizes",[]) if isinstance(x,dict)
                    and type(x.get("width")) is int and type(x.get("height")) is int
                    and x["width"]>0 and x["height"]>0 and isinstance(x.get("url") or x.get("src"),str)]
        need(bool(candidates),"vk_cover_size_unknown")
        best=max(candidates,key=lambda x:x["width"]*x["height"])
        url=best.get("url") or best.get("src")
        try:
            u=urlsplit(url)
            host=u.hostname or ""
            need(u.scheme=="https" and u.port in (None,443) and not u.username and not u.password
                 and u.netloc.lower() in (host,host+":443")
                 and (host.endswith(".userapi.com") or host.endswith(".vkuserphoto.ru")
                      or host.endswith(".vk.com") or host.endswith(".vk.ru")),
                 "vk_cover_host_unverified")
            async with self.session.get(url,allow_redirects=False) as response:
                need(response.status==200,"vk_cover_http")
                data=bytearray()
                async for chunk in response.content.iter_chunked(65536):
                    data.extend(chunk);need(len(data)<=ok.MAX_PHOTO,"vk_cover_size_invalid")
            raw=bytes(data)
            ok.photo_mime(raw)
        except (WelcomeError,ok.OKError):raise
        except Exception:raise WelcomeError("vk_cover_read_failed") from None
        return raw,(best["width"],best["height"])
    async def verify_cover(self,spec):
        source,_=checked_photo(spec)
        try:
            raw,dims=await self.cover_bytes(spec.photo_ref)
        except WelcomeError as exc:
            if (exc.kind=="vk_user_access_required" and spec.vk_write_only and spec.vk_baseline_confirmed
                    and spec.vk_cover_attestation==spec.photo_ref+":"+COVER_SHA256):
                # A separately audited manual binding is allowed ONLY for a
                # known authorization limitation, not a mismatch/network error.
                return spec.photo_ref
            raise
        need(tuple(dims)==COVER_SIZE,"vk_cover_resolution_mismatch")
        digest=hashlib.sha256(raw).hexdigest()
        # Platform may recompress JPEG; only an independently reviewed derivative
        # hash bound to exact photo ID and manifest can authorize that case.
        if digest!=COVER_SHA256:
            need(bool(spec.vk_remote_sha256) and digest==spec.vk_remote_sha256,"vk_cover_not_verified")
            need(compare_cover(source,raw)["matches"],"vk_cover_visual_mismatch")
        return spec.photo_ref
    async def prepare(self,spec,before):return await self.verify_cover(spec)
    async def final_check(self,spec,before,prepared):
        need(prepared==spec.photo_ref,"vk_cover_not_verified")
        # Read-only verification before dispatch; a failure cannot create a post.
        await self.verify_cover(spec)
    async def write(self,spec,before,prepared):
        need(prepared==spec.photo_ref,"vk_cover_not_verified")
        if spec.vk_write_only:
            need(spec.action in {"create","replace"},"vk_write_only_no_edit")
        if spec.action=="edit":
            v=await self.call("wall.edit",owner_id=VK_OWNER,post_id=int(spec.old_id),
                              message=spec.text,attachments=spec.photo_ref)
        else:
            v=await self.call("wall.post",owner_id=VK_OWNER,from_group=1,message=spec.text,attachments=spec.photo_ref)
        need(isinstance(v,dict) and valid_id(str(v.get("post_id",""))),"vk_unconfirmed")
        return str(v["post_id"])
    async def get(self,rid):
        d=await self.call("wall.getById",posts=VK_OWNER+"_"+rid)
        rows=d.get("items") if isinstance(d,dict) else d
        need(isinstance(rows,list) and len(rows)==1,"vk_readback_unknown")
        return self.projection(rows[0])
    async def verify(self,spec,rid,before,prepared):
        try:
            p=await self.get(rid)
        except WelcomeError as exc:
            if exc.kind=="vk_user_access_required" and spec.vk_write_only:
                return "manual_unverified"
            raise
        need(p["id"]==rid and p["text"]==spec.text and p["attachments"]==[spec.photo_ref],"vk_readback_mismatch")
        await self.verify_cover(spec)
        self.verified_hash=ok.digest(p)
        if p["pinned"]:return "pinned"
        need(spec.action!="edit","vk_pin_lost")
        return "manual" if spec.vk_write_only else "unpinned"
    async def pin(self,spec,rid,before):
        if spec.vk_write_only:return "manual"
        rows=await self.inventory(spec)
        pins=[p for p in rows.values() if p["pinned"]]
        if len(pins)==1 and pins[0]["id"]==rid:return "pinned"
        need(pins==([before] if before else []),"vk_pin_changed")
        need(rid in rows and rows[rid]["text"]==spec.text and rows[rid]["attachments"]==[spec.photo_ref],"vk_post_changed")
        v=await self.call("wall.pin",owner_id=VK_OWNER,post_id=int(rid))
        need(v==1 or (isinstance(v,dict) and v.get("success") is True),"vk_pin_unconfirmed")
        return "pinned"

class WelcomeOKClient(ok.Client):
    read_methods=frozenset({"group.getCounters","group.getStatTopics","mediatopic.getByIds","users.hasAppPermission"})
    write_methods=frozenset({"photosV2.getUploadUrl","mediatopic.post","mediatopic.edit","group.pinGroupFeed"})

class OK:
    def __init__(self,client):self.client=client
    async def count(self):
        d=await self.client.call("group.getCounters",group_id=OK_GROUP,counterTypes="themes")
        n=d.get("counters",{}).get("themes") if isinstance(d,dict) and isinstance(d.get("counters"),dict) else None
        need(type(n) is int and n>=0,"ok_unknown_counter")
        return n
    async def get(self,rid):
        # FieldSets requires qualified entity names; bare * is API error 100.
        d=await self.client.call("mediatopic.getByIds",topic_ids=rid,fields="media_topic.*,group_photo.*")
        rows=d.get("media_topics") if isinstance(d,dict) else None
        need(isinstance(rows,list) and len(rows)==1 and isinstance(rows[0],dict),"ok_readback_unknown")
        x=rows[0]
        need(str(x.get("id"))==rid and x.get("owner_ref")=="group:"+OK_GROUP
             and x.get("on_moderation") is not True and x.get("is_product") is not True
             and not x.get("has_more") and not x.get("is_text_cut") and not x.get("is_unpublished_post")
             and not x.get("is_hidden_post"),"ok_wrong_or_unavailable_topic")
        media=x.get("media")
        need(isinstance(media,list) and all(isinstance(z,dict) for z in media),"ok_media_unknown")
        text=[];photos=[];links=[]
        for z in media:
            typ=z.get("type")
            if typ=="text":
                need(isinstance(z.get("text"),str),"ok_text_unknown");text.append(z["text"])
            elif typ=="photo":
                refs=z.get("photo_refs")
                need(isinstance(refs,list) and refs and all(re.fullmatch(r"group_photo:[1-9][0-9]*",r or "") for r in refs),"ok_photo_unknown")
                photos.extend(r.split(":",1)[1] for r in refs)
            elif typ=="link":
                url=z.get("url")
                if not url and isinstance(z.get("link_ref"),str):
                    ents=d.get("entities",{}).get("links",[])
                    matches=[q for q in ents if isinstance(q,dict) and q.get("ref")==z["link_ref"]]
                    if len(matches)==1:url=matches[0].get("url")
                need(isinstance(url,str) and url.startswith("https://"),"ok_link_unknown");links.append(url)
            else:raise WelcomeError("ok_extra_media_review")
        need(len(photos)==1 and len(text)==1 and len(links)<=1,"ok_media_unknown")
        sticky=x.get("is_sticky")
        # No guessing of missing sticky => no automatic toggle.
        sticky=sticky if isinstance(sticky,bool) else None
        event=None
        stream=d.get("stream_response")
        if isinstance(stream,dict) and isinstance(stream.get("feeds"),list):
            # Only exact owner and topic references from this single-topic response.
            matches=[f for f in stream["feeds"] if isinstance(f,dict) and
                     f.get("owner_ref")=="group:"+OK_GROUP and f.get("topic_ref")=="media_topic:"+rid
                     and isinstance(f.get("pin_id"),str) and f["pin_id"]]
            if len(matches)==1:event=matches[0]["pin_id"]
        return {"id":rid,"text":text[0],"photos":photos,"links":links,
                "sticky":sticky,"modifiable":x.get("is_unmodifiable") is not True,
                "group_author":x.get("is_on_behalf_of_group") is True},event
    async def inventory(self):
        count=await self.count()
        if count==0:return {}
        ids=[];anchor=None
        for _ in range(20):
            params={"gid":OK_GROUP,"count":50,"fields":"id"}
            if anchor:params["anchor"]=anchor
            d=await self.client.call("group.getStatTopics",**params)
            need(isinstance(d,dict) and isinstance(d.get("topics"),list),"ok_inventory_unknown")
            for x in d["topics"]:
                rid=str(x.get("id",""))
                need(valid_id(rid) and rid not in ids,"ok_inventory_unknown");ids.append(rid)
            if d.get("has_more") is False:break
            nxt=d.get("anchor")
            need(d.get("has_more") is True and isinstance(nxt,str) and nxt and nxt!=anchor,"ok_inventory_unknown")
            anchor=nxt
        need(len(ids)==count,"ok_inventory_incomplete")
        return {rid:(await self.get(rid))[0] for rid in ids}
    async def preflight(self,spec):
        need(self.client.settings.group==OK_GROUP,"ok_wrong_group")
        rows=await self.inventory()
        if spec.action=="create":
            # Stat API omits unviewed topics; only zero counter proves no existing topics.
            need(not rows,"ok_existing_topics_require_review")
            return None
        old=rows.get(spec.old_id)
        old_check(spec,old)
        need(not review_record(spec,old) and "добро пожаловать" in old["text"].lower()
             and "forest fair" in old["text"].lower(),"ok_not_welcome_record")
        need(old["sticky"] is True,"ok_pinned_state_unverified")
        if spec.action=="edit":need(old["modifiable"] and old["group_author"],"ok_edit_not_available")
        need(not any(p["text"]==spec.text and (spec.action!="edit" or rid!=spec.old_id) for rid,p in rows.items()),
             "duplicate_detected")
        return old
    async def prepare(self,spec,before):
        # Edit also receives the sole approved local cover; old remote photo
        # IDs cannot silently substitute a different image.
        checked_photo(spec)
        token=await self.client.photo(spec.photo_path,expected_hash=spec.photo_hash)
        need(isinstance(token,str) and bool(token),"ok_photo_unconfirmed")
        return {"id":token}
    async def write(self,spec,before,prepared):
        payload={"media":[{"type":"text","text":spec.text},{"type":"photo","list":[prepared]},
                          {"type":"link","url":SITE}]}
        if spec.action!="edit":
            payload.update(onBehalfOfGroup="true",disableComments="false")
        attachment=ok.compact(payload)
        if spec.action=="edit":
            v=await self.client.call("mediatopic.edit",topic_id=spec.old_id,attachment=attachment)
        else:
            v=await self.client.call("mediatopic.post",type="GROUP_THEME",gid=OK_GROUP,attachment=attachment)
        need(valid_id(v),"ok_unconfirmed")
        return v
    async def verify(self,spec,rid,before,prepared):
        p,event=await self.get(rid)
        need(p["text"]==spec.text and p["links"]==[SITE] and p["group_author"],"ok_readback_mismatch")
        need(len(p["photos"])==1,"ok_photo_readback_mismatch")
        self.verified_hash=ok.digest(p)
        if p["sticky"] is True:return "pinned"
        if spec.action=="edit":raise WelcomeError("ok_pin_lost")
        return "unpinned" if p["sticky"] is False and event else "manual"
    async def pin(self,spec,rid,before):
        # pinGroupFeed toggles state; exact event and explicit false required.
        p,event=await self.get(rid)
        need(p["text"]==spec.text and p["links"]==[SITE] and p["group_author"],"ok_post_changed")
        if p["sticky"] is True:return "pinned"
        if p["sticky"] is not False or not event:return "manual"
        if before:
            old,_=await self.get(spec.old_id)
            need(old==before,"ok_pin_changed")
        v=await self.client.call("group.pinGroupFeed",pin_id=event)
        need(isinstance(v,dict) and v.get("success") is True,"ok_pin_unconfirmed")
        return "pinned"
