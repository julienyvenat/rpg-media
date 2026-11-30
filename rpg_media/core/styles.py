from dataclasses import dataclass
from string import Formatter

from rpg_media.providers.images import ImageRequest, ProviderError

FORMATS = {"portrait":(1024,1024),"scene":(1536,1024),"battlemap":(1024,1024),"cover":(1024,1536),"map":(1536,1024)}


@dataclass(frozen=True)
class Style:
    id: str
    name: dict[str,str]
    prompt_template: str
    version: int = 1
    universe_ref: str | None = None


PRESETS = (
    Style("style/fantasy",{"en":"Fantasy painting","fr":"Peinture fantastique"},"Fantasy illustration, painterly lighting. {prompt}"),
    Style("style/ink",{"en":"Ink drawing","fr":"Dessin à l'encre"},"Black ink illustration with clear silhouettes. {prompt}"),
    Style("style/tactical",{"en":"Tactical map","fr":"Carte tactique"},"Orthographic top-down map, no perspective, no text, no grid. {prompt}"),
    Style("style/world-map",{"en":"World map","fr":"Carte du monde"},"Illustrated world map seen from above, coastlines, relief and regions, no text, no labels, no grid. {prompt}"),
)


class StyleCatalog:
    def __init__(self, universe_styles=()):
        self.styles = list(PRESETS)+list(universe_styles)
        seen=set()
        for style in self.styles:
            key=(style.universe_ref,style.id)
            if key in seen or style.version<1 or set(style.name)!={"en","fr"}:
                raise ProviderError("invalid_style")
            seen.add(key)
            for _,field,format_spec,conversion in Formatter().parse(style.prompt_template):
                if field is not None and (field!="prompt" or format_spec or conversion):
                    raise ProviderError("invalid_style")

    def list(self, universe_ref=None):
        return [s for s in self.styles if s.universe_ref in (None,universe_ref)]

    def apply(self, request: ImageRequest, style_id: str | None, universe_ref=None):
        if style_id is None:
            return request, None
        choices=[s for s in self.list(universe_ref) if s.id==style_id]
        if not choices:
            raise ProviderError("style_not_found")
        style=next((s for s in choices if s.universe_ref==universe_ref),choices[0])
        return request.model_copy(update={"prompt":style.prompt_template.format(prompt=request.prompt)}), style
