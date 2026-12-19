# -*- coding: utf-8 -*-
"""files 文件扩展（选择并读取文件、下载文本/URL）"""

def _files_download_dir():
    """下载目录：默认系统“下载”文件夹，可用 SCRATCH_DOWNLOAD_DIR 覆盖"""
    import os
    path = os.environ.get('SCRATCH_DOWNLOAD_DIR') \
        or os.path.join(os.path.expanduser('~'), 'Downloads')
    try:
        os.makedirs(path, exist_ok=True)
    except OSError:
        return None
    return path


def _files_save(data, filename, directory=None):
    """把字节写入下载目录，返回实际路径（失败时为空字符串）"""
    import os
    name = os.path.basename(_sc_str(filename).replace('\\', '/')).strip()
    if not name:
        name = 'download.txt'
    if not _asset_basename_allowed(name) or len(data) > _ASSET_INPUT_LIMIT:
        return ''
    folder = directory or _files_download_dir()
    if folder is None:
        return ''
    try:
        os.makedirs(folder, exist_ok=True)
        path = os.path.join(folder, name)
        with open(path, 'xb') as handle:
            handle.write(data)
    except OSError:
        return ''
    return path


def _files_fetch(url, allow_network=False):
    """读取 data: URL 或授权后的 HTTP(S) 内容。"""
    return _bounded_url_data(url, allow_network)[0]


def _files_pick_file(extension, as_mode):
    """弹出系统文件选择框；取消或没有图形界面时返回空字符串"""
    extension = _sc_str(extension).strip()
    try:
        import tkinter
        from tkinter import filedialog
    except Exception:
        return ''
    try:
        root = tkinter.Tk()
        root.withdraw()
        try:
            root.attributes('-topmost', True)
        except Exception:
            pass
        pattern = '*' + extension if extension else '*.*'
        path = filedialog.askopenfilename(
            filetypes=[('Files', pattern), ('All files', '*.*')])
        root.destroy()
    except Exception:
        return ''
    if not path:
        return ''
    try:
        if _sc_str(as_mode).strip().lower() == 'url':
            import base64
            import mimetypes
            mime = mimetypes.guess_type(path)[0] or 'application/octet-stream'
            with open(path, 'rb') as handle:
                payload = handle.read()
            return ('data:%s;base64,%s'
                    % (mime, base64.b64encode(payload).decode('ascii')))
        with open(path, 'r', encoding='utf-8', errors='replace') as handle:
            return handle.read()
    except OSError:
        return ''


def _extension_files(runtime, sprite, opcode, inputs, fields):
    """files：读取本地文件、下载文本/URL"""
    key = str(opcode).lower().replace('_', '')
    if key.endswith('setopenmode'):
        runtime._files_open_mode = _sc_str(
            _ext_input(inputs, fields, 'MODE', 'mode', default='modal'))
        return 0
    if 'showpicker' in key:
        if not _host_file_allowed(runtime, 'read'):
            return ''
        # 有 as 参数的积木才有这个输入，没有时按文本读取
        as_mode = _ext_input(inputs, fields, 'AS', 'as', default='text')
        extension = _sc_str(
            _ext_input(inputs, fields, 'EXTENSION', 'extension', default=''))
        if getattr(runtime, 'headless', False):
            return ''
        return _files_pick_file(extension, as_mode)
    if key.endswith('downloadurl'):
        if not _host_file_allowed(runtime, 'write'):
            return 0
        url = _sc_str(_ext_input(inputs, fields, 'URL', 'url', default=''))
        name = _sc_str(
            _ext_input(inputs, fields, 'FILE', 'file', default='download.txt'))
        data = _files_fetch(url, allow_network=runtime.capabilities.get('network', False))
        if data is not None:
            _files_save(data, name, getattr(runtime, '_files_download_dir', None))
        return 0
    if key.endswith('download'):
        if not _host_file_allowed(runtime, 'write'):
            return 0
        text = _sc_str(_ext_input(inputs, fields, 'TEXT', 'text', default=''))
        name = _sc_str(
            _ext_input(inputs, fields, 'FILE', 'file', default='save.txt'))
        _files_save(text.encode('utf-8'), name,
                    getattr(runtime, '_files_download_dir', None))
        return 0
    return 0
