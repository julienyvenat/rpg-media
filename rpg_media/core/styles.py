from dataclasses import dataclass
from string import Formatter

from rpg_media.providers.images import ImageRequest, ProviderError

from .art_direction import compose

FORMATS = {"portrait":(1024,1024),"scene":(1536,1024),"battlemap":(1024,1024),"cover":(1024,1536),"map":(1536,1024),
         # Objet seul (planche de référence, CDC Direction artistique par univers, lot 2).
         "item":(1024,1024)}


@dataclass(frozen=True)
class Style:
    id: str
    name: dict[str,str]
    prompt_template: str
    version: int = 1
    universe_ref: str | None = None
    # Types d'image auxquels le style s'applique ; None : tous.
    supported_types: tuple[str,...] | None = None
    # Type de vue de la charte (EX-DA-1), gardé sous la fiche de l'univers qui en remplace le rendu (DAU-6) ; None : le
    # style n'est qu'un rendu, remplacé en entier.
    view: str | None = None


# Cartes (CDC « Direction artistique », EX-DA-1) : vue aérienne oblique peinte pour le monde et les régions,
# vue de dessus peinte pour les lieux d'exploration et les battlemaps. Le service trace la grille lui-même.
PRESETS = (
    Style("style/fantasy",{"en":"Fantasy painting","fr":"Peinture fantastique"},"Fantasy illustration, painterly lighting. {prompt}"),
    Style("style/ink",{"en":"Ink drawing","fr":"Dessin à l'encre"},"Black ink illustration with clear silhouettes. {prompt}"),
    Style("style/tactical",{"en":"Tactical map","fr":"Carte tactique"},"Orthographic top-down map, no perspective, no text, no grid. {prompt}",
          view="Orthographic top-down map, no perspective, no text, no grid."),
    Style("style/world-map",{"en":"World map","fr":"Carte du monde"},
          "Painted world map, oblique aerial view from high above, continents, seas, relief and regions, "
          "dramatic lighting, no text, no labels, no grid. {prompt}",version=2,supported_types=("map",),
          view="World map, oblique aerial view from high above, continents, seas, relief and regions, "
               "no text, no labels, no grid."),
    Style("style/region-map",{"en":"Region map","fr":"Carte de région"},
          "Painted region map, oblique aerial view, terrain, rivers, roads, settlements and landmarks, "
          "dramatic lighting, no text, no labels, no grid. {prompt}",supported_types=("map",),
          view="Region map, oblique aerial view, terrain, rivers, roads, settlements and landmarks, "
               "no text, no labels, no grid."),
    Style("style/place-map",{"en":"Location map","fr":"Plan de lieu"},
          "Painted location map, top-down view from directly above, readable floor plan of the place, "
          "dramatic lighting, no text, no labels, no grid. {prompt}",supported_types=("map",),
          view="Location map, top-down view from directly above, readable floor plan of the place, "
               "no text, no labels, no grid."),
    Style("style/battlemap",{"en":"Battle map","fr":"Battlemap"},
          "Painted battle map, top-down view from directly above, no perspective, readable terrain and obstacles, "
          "dramatic lighting, no text, no labels, no grid. {prompt}",supported_types=("battlemap",),
          view="Battle map, top-down view from directly above, no perspective, readable terrain and obstacles, "
               "no text, no labels, no grid."),
)

# Style appliqué quand la génération d'une carte n'en précise aucun.
DEFAULT_STYLES = {"map":"style/world-map","battlemap":"style/battlemap"}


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

    def list(self, universe_ref=None, type=None):
        return [s for s in self.styles if s.universe_ref in (None,universe_ref)
                and (type is None or s.supported_types is None or type in s.supported_types)]

    def apply(self, request: ImageRequest, style_id: str | None, universe_ref=None, art=None):
        """`art` : fiche de l'univers (art_direction.py) ; elle remplace le rendu du style, jamais son type de vue. Une
        précision qui complète une fiche vide s'ajoute au style."""
        style_id = style_id or DEFAULT_STYLES.get(request.type)
        style = None
        if style_id is not None:
            choices=[s for s in self.list(universe_ref,request.type) if s.id==style_id]
            if not choices:
                raise ProviderError("style_not_found")
            style=next((s for s in choices if s.universe_ref==universe_ref),choices[0])
        if art is not None and (art.replaces_charter or style is None):
            prompt=" ".join(part for part in (style.view if style else None, compose(art), request.prompt) if part)
        elif style is not None:
            # Fiche vide et précision qui complète (lot 3) : elle s'ajoute à la charte, devant la demande.
            prompt=style.prompt_template.format(prompt=" ".join(part for part in (compose(art) if art else None, request.prompt) if part))
        else:
            return request, None
        return request.model_copy(update={"prompt":prompt}), style
