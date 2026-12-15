"""The XML templates of the WMS/WMTS responses."""
from importlib.resources import files

import jinja2
from fastapi.templating import Jinja2Templates

# Autoescaping is switched on explicitly: left to itself Jinja only escapes templates named
# *.html or *.xml, not *.xml.j2, and request input would end up as markup in the responses.
TEMPLATES = Jinja2Templates(env=jinja2.Environment(
    loader=jinja2.FileSystemLoader(str(files("sat_wms").joinpath("templates"))),
    autoescape=True,
))
