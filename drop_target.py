#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
macOS 原生多文件拖放支持（纯标准库 ctypes + Objective-C 运行时）。
不依赖 tkinterdnd2 / pyobjc，兼容 Tk 8.6 / Tk 9.0 及 Intel / Apple Silicon。
"""
from __future__ import annotations

import ctypes
import sys

P = ctypes.c_void_p
IDX = ctypes.c_size_t          # NSUInteger / NSDragOperation (64-bit)
BOOL = ctypes.c_int8           # macOS 64-bit BOOL (signed char)


class NSRect(ctypes.Structure):
    _fields_ = [
        ("x", ctypes.c_double),
        ("y", ctypes.c_double),
        ("w", ctypes.c_double),
        ("h", ctypes.c_double),
    ]


_is_mac = sys.platform == "darwin"
_objc = None
_MSGSEND_ADDR = None
_msg_cache: dict = {}
_filename_type_obj = None
_file_url_type_obj = None

_callbacks: dict[str, object] = {}
_views: dict[str, object] = {}
_view_meta: dict[int, str] = {}
_keep_alive: list[object] = []
_class_ready = False
_drop_class = None


def _load():
    global _objc, _MSGSEND_ADDR
    if _objc is not None:
        return _objc
    objc = ctypes.CDLL("/usr/lib/libobjc.A.dylib")
    ctypes.CDLL("/System/Library/Frameworks/Foundation.framework/Foundation", mode=ctypes.RTLD_GLOBAL)
    ctypes.CDLL("/System/Library/Frameworks/AppKit.framework/AppKit", mode=ctypes.RTLD_GLOBAL)

    objc.objc_getClass.argtypes = [ctypes.c_char_p]
    objc.objc_getClass.restype = P
    objc.sel_registerName.argtypes = [ctypes.c_char_p]
    objc.sel_registerName.restype = P
    objc.objc_allocateClassPair.argtypes = [P, ctypes.c_char_p, IDX]
    objc.objc_allocateClassPair.restype = P
    objc.objc_registerClassPair.argtypes = [P]
    objc.objc_registerClassPair.restype = None
    objc.class_addMethod.argtypes = [P, P, P, ctypes.c_char_p]
    objc.class_addMethod.restype = ctypes.c_int
    objc.class_addProtocol.argtypes = [P, P]
    objc.class_addProtocol.restype = ctypes.c_int
    objc.objc_getProtocol.argtypes = [ctypes.c_char_p]
    objc.objc_getProtocol.restype = P
    objc.objc_msgSend.restype = P
    objc.objc_msgSend.argtypes = [P, P]
    _MSGSEND_ADDR = ctypes.cast(objc.objc_msgSend, ctypes.c_void_p).value
    _objc = objc
    return objc


def _msg(restype, *argtypes):
    key = (restype, argtypes)
    fn = _msg_cache.get(key)
    if fn is None:
        proto = ctypes.CFUNCTYPE(restype, P, P, *argtypes)
        fn = proto(_MSGSEND_ADDR)
        _msg_cache[key] = fn
    return fn


def _cls(name: str):
    return _load().objc_getClass(name.encode())


def _seln(name: str):
    return _load().sel_registerName(name.encode())


def _send(obj, sel, *args):
    return _msg(P, *([P] * len(args)))(obj, sel, *args)


def _send_count(obj, sel) -> int:
    return int(_msg(IDX)(obj, sel))


def _send_bool_p(obj, sel, arg) -> bool:
    return bool(_msg(BOOL, P)(obj, sel, arg))


def _send_cstr(obj, sel):
    return _msg(ctypes.c_char_p)(obj, sel)


def _alloc_nsstring(utf8_bytes: bytes):
    ns = _msg(P)(_cls("NSString"), _seln("alloc"))
    ns = _msg(P, ctypes.c_char_p)(ns, _seln("initWithUTF8String:"), utf8_bytes)
    _keep_alive.append(ns)
    return ns


def _filename_type():
    global _filename_type_obj
    if _filename_type_obj is None:
        _filename_type_obj = _alloc_nsstring(b"NSFilenamesPboardType")
    return _filename_type_obj


def _file_url_type():
    global _file_url_type_obj
    if _file_url_type_obj is None:
        _file_url_type_obj = _alloc_nsstring(b"public.file-url")
    return _file_url_type_obj


def _has_file_payload(sender) -> bool:
    try:
        pboard = _send(sender, _seln("draggingPasteboard"))
        if not pboard:
            return False
        types = _send(pboard, _seln("types"))
        if not types:
            return False
        contains = _seln("containsObject:")
        return _send_bool_p(types, contains, _filename_type()) or _send_bool_p(
            types, contains, _file_url_type()
        )
    except Exception:
        return False


def _extract_dropped_paths(sender) -> tuple[str, ...]:
    pboard = _send(sender, _seln("draggingPasteboard"))
    if not pboard:
        return ()

    paths: list[str] = []
    # 1. NSFilenamesPboardType -> NSArray<NSString*>
    arr = _msg(P, P)(pboard, _seln("propertyListForType:"), _filename_type())
    if arr:
        cnt = _send_count(arr, _seln("count"))
        obj_at = _seln("objectAtIndex:")
        utf8_sel = _seln("UTF8String")
        for idx in range(cnt):
            ns_path = _msg(P, IDX)(arr, obj_at, idx)
            if ns_path:
                cpath = _send_cstr(ns_path, utf8_sel)
                if cpath:
                    paths.append(cpath.decode("utf-8", "replace"))
        if paths:
            return tuple(paths)

    # 2. Fallback to pasteboardItems + public.file-url
    items = _send(pboard, _seln("pasteboardItems"))
    if items:
        cnt = _send_count(items, _seln("count"))
        obj_at = _seln("objectAtIndex:")
        str_for = _seln("stringForType:")
        url_with = _seln("URLWithString:")
        path_sel = _seln("path")
        utf8_sel = _seln("UTF8String")
        nsurl_cls = _cls("NSURL")
        for idx in range(cnt):
            item = _msg(P, IDX)(items, obj_at, idx)
            if not item:
                continue
            url_str = _msg(P, P)(item, str_for, _file_url_type())
            if not url_str:
                continue
            nsurl = _msg(P, P)(nsurl_cls, url_with, url_str)
            if not nsurl:
                continue
            ns_path = _send(nsurl, path_sel)
            if not ns_path:
                continue
            cpath = _send_cstr(ns_path, utf8_sel)
            if cpath:
                paths.append(cpath.decode("utf-8", "replace"))
    return tuple(paths)


IMP_DRAG = ctypes.CFUNCTYPE(IDX, P, P, P)
IMP_BOOL = ctypes.CFUNCTYPE(BOOL, P, P, P)
IMP_VOID = ctypes.CFUNCTYPE(None, P, P, P)


def _imp_entered(self_, cmd, sender):
    return 1 if _has_file_payload(sender) else 0


def _imp_updated(self_, cmd, sender):
    return 1 if _has_file_payload(sender) else 0


def _imp_prepare(self_, cmd, sender):
    return 1 if _has_file_payload(sender) else 0


def _imp_perform(self_, cmd, sender):
    try:
        token = _view_meta.get(int(self_))
        cb = _callbacks.get(token) if token else None
        if not cb:
            return 0
        paths = _extract_dropped_paths(sender)
        if not paths:
            return 0
        cb(paths)  # type: ignore[operator]
        return 1
    except Exception:
        return 0


def _make_event_forwarder(sel_name: str):
    def _imp(self_, cmd, event):
        try:
            superview = _send(self_, _seln("superview"))
            if superview:
                _msg(None, P)(superview, _seln(sel_name), event)
        except Exception:
            pass
    return _imp


def _build_class():
    global _class_ready, _drop_class
    if _class_ready:
        return _drop_class
    objc = _load()
    name = b"PRProjPackagerDropView1"
    newcls = objc.objc_allocateClassPair(_cls("NSView"), name, 0)
    if not newcls:
        _drop_class = objc.objc_getClass(name)
        _class_ready = True
        return _drop_class

    for sel_name, fn in [
        ("draggingEntered:", _imp_entered),
        ("draggingUpdated:", _imp_updated),
    ]:
        imp = IMP_DRAG(fn)
        objc.class_addMethod(newcls, _seln(sel_name), ctypes.cast(imp, P), b"Q@:@")
        _keep_alive.append(imp)

    for sel_name, fn in [
        ("prepareForDragOperation:", _imp_prepare),
        ("performDragOperation:", _imp_perform),
    ]:
        imp = IMP_BOOL(fn)
        objc.class_addMethod(newcls, _seln(sel_name), ctypes.cast(imp, P), b"c@:@")
        _keep_alive.append(imp)

    for sel_name in (
        "mouseDown:",
        "mouseUp:",
        "mouseDragged:",
        "rightMouseDown:",
        "rightMouseUp:",
        "scrollWheel:",
    ):
        imp = IMP_VOID(_make_event_forwarder(sel_name))
        objc.class_addMethod(newcls, _seln(sel_name), ctypes.cast(imp, P), b"v@:@")
        _keep_alive.append(imp)

    try:
        proto = objc.objc_getProtocol(b"NSDraggingDestination")
        if proto:
            objc.class_addProtocol(newcls, proto)
    except Exception:
        pass

    objc.objc_registerClassPair(newcls)
    _drop_class = newcls
    _class_ready = True
    return newcls


def _compute_frame(root, widget) -> NSRect:
    rx = widget.winfo_rootx() - root.winfo_rootx()
    ry = widget.winfo_rooty() - root.winfo_rooty()
    w = max(1, widget.winfo_width())
    h = max(1, widget.winfo_height())
    win_h = max(1, root.winfo_height())
    mac_y = win_h - ry - h
    return NSRect(rx, mac_y, w, h)


def enable_drop(root, widget, on_drop_paths) -> bool:
    """在指定 Tk 控件上启用 macOS 原生多文件拖放；on_drop_paths 仅做入队，不得直接操作 Tk。"""
    if not _is_mac:
        return False
    try:
        root.update_idletasks()
        cls = _build_class()

        nsapp = _send(_cls("NSApplication"), _seln("sharedApplication"))
        window = _send(nsapp, _seln("keyWindow")) or _send(nsapp, _seln("mainWindow"))
        if not window:
            wins = _send(nsapp, _seln("windows"))
            if wins and _send_count(wins, _seln("count")) > 0:
                window = _msg(P, IDX)(wins, _seln("objectAtIndex:"), 0)
        if not window:
            return False
        content = _send(window, _seln("contentView"))
        if not content:
            return False

        frame = _compute_frame(root, widget)
        inst = _msg(P, NSRect)(_send(cls, _seln("alloc")), _seln("initWithFrame:"), frame)

        arr = _send(_cls("NSMutableArray"), _seln("array"))
        _msg(None, P)(arr, _seln("addObject:"), _filename_type())
        _msg(None, P)(arr, _seln("addObject:"), _file_url_type())
        _msg(None, P)(inst, _seln("registerForDraggedTypes:"), arr)
        _msg(None, P)(content, _seln("addSubview:"), inst)

        token = f"{id(widget)}:{id(on_drop_paths)}"
        _callbacks[token] = on_drop_paths
        _views[token] = inst
        _view_meta[int(inst)] = token

        pending = {"id": None}

        def _sync_frame() -> None:
            pending["id"] = None
            try:
                if not root.winfo_exists() or not widget.winfo_exists():
                    return
                new_frame = _compute_frame(root, widget)
                _msg(None, NSRect)(inst, _seln("setFrame:"), new_frame)
            except Exception:
                pass

        def _schedule_sync(_event=None) -> None:
            if pending["id"] is None:
                try:
                    pending["id"] = root.after_idle(_sync_frame)
                except Exception:
                    pass

        root.bind("<Configure>", _schedule_sync, add="+")
        widget.bind("<Configure>", _schedule_sync, add="+")
        return True
    except Exception:
        return False
