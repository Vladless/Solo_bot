import sys

from services.web import packs


sys.modules[__name__] = packs
