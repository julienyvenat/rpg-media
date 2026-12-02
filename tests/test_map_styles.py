"""Style des cartes générées (CDC « Direction artistique », lot 5, EX-DA-1) : vue aérienne oblique peinte
pour le monde et les régions, vue de dessus peinte pour les lieux d'exploration et les battlemaps."""
import pytest
from sqlmodel import Session

from rpg_media.core.models import Job
from .test_rest import image_request, rest  # noqa: F401
from .test_storage import headers, settings  # noqa: F401

GRID = {'columns': 2, 'rows': 2, 'cell_size_px': 32}
CARTES = {
    'monde': ({'type': 'map', 'width': 96, 'height': 64}, 'style/world-map', 'oblique aerial view'),
    'région': ({'type': 'map', 'width': 96, 'height': 64}, 'style/region-map', 'oblique aerial view'),
    'lieu': ({'type': 'map', 'width': 96, 'height': 64}, 'style/place-map', 'top-down view'),
    'battlemap': ({'type': 'battlemap', 'width': 64, 'height': 64, 'grid': GRID}, 'style/battlemap', 'top-down view'),
}


def submit(client, key, image, style_id=None):
    body = image_request(image={'prompt': 'Vallée des brumes', **image})
    if style_id:
        body['style_id'] = style_id
    return client.post('/api/v1/images', json=body, headers=headers(key, scope='media:generate'))


def stored(client, response):
    with Session(client.app.state.store.engine) as session:
        return session.get(Job, response.json()['id']).request


@pytest.mark.parametrize('carte', CARTES)
def test_each_map_type_gets_its_painted_view(rest, carte):
    client, key, _ = rest
    image, style_id, view = CARTES[carte]
    response = submit(client, key, image, style_id)
    assert response.status_code == 202, response.text
    request = stored(client, response)
    prompt = request['image']['prompt'].lower()
    assert request['style']['id'] == style_id
    assert 'painted' in prompt and view in prompt and 'dramatic lighting' in prompt and 'no text' in prompt
    assert request['image']['prompt'].endswith('Vallée des brumes') and request['input_prompt'] == 'Vallée des brumes'
    # Le service trace lui-même la grille : jamais demandée au modèle.
    assert 'no grid' in prompt


@pytest.mark.parametrize('image,style_id', [
    (CARTES['monde'][0], 'style/world-map'), (CARTES['battlemap'][0], 'style/battlemap')])
def test_map_types_default_to_their_style(rest, image, style_id):
    client, key, _ = rest
    response = submit(client, key, image)
    assert response.status_code == 202, response.text
    assert stored(client, response)['style'] == {'id': style_id, 'version': 2 if style_id == 'style/world-map' else 1}


def test_map_styles_are_offered_only_for_their_type(rest):
    client, key, _ = rest
    def offered(kind):
        return {item['id'] for item in client.get(f'/api/v1/styles?type={kind}', headers=headers(key)).json()['items']}
    assert {'style/world-map', 'style/region-map', 'style/place-map'} <= offered('map')
    assert 'style/battlemap' not in offered('map')
    assert 'style/battlemap' in offered('battlemap') and 'style/region-map' not in offered('battlemap')
    assert not {'style/world-map', 'style/region-map', 'style/place-map', 'style/battlemap'} & offered('scene')
    # Un style de carte demandé pour un autre type est refusé, pas appliqué.
    response = submit(client, key, {'type': 'scene', 'width': 64, 'height': 64}, 'style/region-map')
    assert response.status_code == 422 and response.json()['error']['details'] == [{'code': 'style_not_found'}]
