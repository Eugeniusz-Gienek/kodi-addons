#!/usr/bin/env python3
# Copyright 2026 Eugeniusz-Gienek
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#      http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.
"""Builds the Kodi repository site: each add-on zipped, addons.xml with its md5, sha256 of every zip,
the icons Kodi shows while browsing, and an index page for Kodi's "Install from zip file".

    tools/build_repo.py <output dir> [add-on dir ...]
"""

import hashlib
import os
import re
import shutil
import sys
import xml.etree.ElementTree as ET
import zipfile

SKIP_DIRS = {"__pycache__", ".git", "tests"}
SKIP_FILES = {".gitignore", ".DS_Store"}


def addon_info(path):
    tree = ET.parse(os.path.join(path, "addon.xml"))
    root = tree.getroot()
    return root.get("id"), root.get("version"), root


def zip_addon(path, addon_id, version, out_dir):
    target_dir = os.path.join(out_dir, addon_id)
    os.makedirs(target_dir, exist_ok=True)
    zip_path = os.path.join(target_dir, "%s-%s.zip" % (addon_id, version))
    with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED) as z:
        for base, dirs, files in os.walk(path):
            dirs[:] = sorted(d for d in dirs if d not in SKIP_DIRS)
            for name in sorted(files):
                if name in SKIP_FILES or name.endswith(".pyc"):
                    continue
                full = os.path.join(base, name)
                arc = os.path.join(addon_id, os.path.relpath(full, path))
                info = zipfile.ZipInfo(arc, date_time=(2026, 1, 1, 0, 0, 0))
                # Executables keep their bit (Kodi's unzip may ignore it; the add-on sets it again anyway)
                mode = os.stat(full).st_mode & 0o777
                info.external_attr = (0o100000 | mode) << 16
                info.compress_type = zipfile.ZIP_DEFLATED
                with open(full, "rb") as f:
                    z.writestr(info, f.read())
    with open(zip_path, "rb") as f:
        digest = hashlib.sha256(f.read()).hexdigest()
    with open(zip_path + ".sha256", "w") as f:
        f.write(digest)
    return zip_path


def copy_assets(path, addon_id, root, out_dir):
    """Kodi shows these while browsing the repository, before anything is installed"""
    for tag in ("icon", "fanart", "banner", "clearlogo"):
        el = root.find("./extension[@point='xbmc.addon.metadata']/assets/" + tag)
        if el is not None and el.text:
            src = os.path.join(path, el.text)
            dst = os.path.join(out_dir, addon_id, el.text)
            os.makedirs(os.path.dirname(dst), exist_ok=True)
            shutil.copyfile(src, dst)


def main(out_dir, addon_dirs):
    if os.path.exists(out_dir):
        shutil.rmtree(out_dir)
    os.makedirs(out_dir)
    entries = []
    links = []
    for path in addon_dirs:
        addon_id, version, root = addon_info(path)
        zip_path = zip_addon(path, addon_id, version, out_dir)
        copy_assets(path, addon_id, root, out_dir)
        with open(os.path.join(path, "addon.xml"), encoding="utf-8") as f:
            xml = f.read()
        entries.append(re.sub(r"^<\?xml[^>]*\?>\s*", "", xml).strip())
        if addon_id.startswith("repository."):
            # At the top too, easy to pick in "Install from zip file"
            shutil.copyfile(zip_path, os.path.join(out_dir, os.path.basename(zip_path)))
            links.append(os.path.basename(zip_path))
        print("%s %s" % (addon_id, version))
    addons = '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n<addons>\n' + \
             "\n".join(entries) + "\n</addons>\n"
    with open(os.path.join(out_dir, "addons.xml"), "w", encoding="utf-8") as f:
        f.write(addons)
    with open(os.path.join(out_dir, "addons.xml.md5"), "w") as f:
        f.write(hashlib.md5(addons.encode("utf-8")).hexdigest())
    # Kodi's file manager reads the links of a plain page like this one. It also remembers what it saw here, and
    # later treats a file in this folder that wasn't listed as missing, without even asking the server: so
    # everything Kodi reads from this folder is listed, addons.xml.md5 above all (the repository checks it first)
    files = links + ["addons.xml", "addons.xml.md5"]
    items = "\n".join('<li><a href="%s">%s</a></li>' % (l, l) for l in files)
    with open(os.path.join(out_dir, "index.html"), "w", encoding="utf-8") as f:
        f.write("<!DOCTYPE html>\n<html><head><meta charset=\"utf-8\"><title>Kodi add-ons</title></head>"
                "<body><h1>Kodi add-ons by Eugeniusz-Gienek</h1>\n<p>In Kodi: add this address as a file "
                "source, then Add-ons &rarr; Install from zip file &rarr; the repository below.</p>\n<ul>\n%s\n"
                "</ul></body></html>\n" % items)
    open(os.path.join(out_dir, ".nojekyll"), "w").close()


if __name__ == "__main__":
    main(sys.argv[1], sys.argv[2:])
