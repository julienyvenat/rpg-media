from decimal import Decimal
from .images import RemoteImageProvider, ImageResult, ProviderError, aspect_ratio, finish_image


async def validate_personal_key(provider):
    result = await provider.json_request('GET', 'https://openrouter.ai/api/v1/key',
                                         headers={'Authorization': 'Bearer ' + provider.api_key})
    try:
        data = result['data']
        cap = Decimal(str(data['limit']))
        remaining = Decimal(str(data['limit_remaining']))
        if not cap.is_finite() or not remaining.is_finite() or cap <= 0 or remaining <= 0:
            raise ValueError()
        approved = getattr(provider, 'approved_limit_usd', None)
        available = getattr(provider, 'remaining_budget_usd', None)
        if ((approved is not None and cap > approved)
                or (available is not None and remaining > available) or remaining > cap):
            raise ProviderError('personal_key_limit_exceeded')
        return remaining
    except ProviderError:
        raise
    except Exception:
        raise ProviderError('personal_key_limit_required') from None


class PersonalImageProvider(RemoteImageProvider):
    name = 'openrouter'
    supported_sizes = None

    async def validate_model(self):
        catalogue = await self.json_request('GET', 'https://openrouter.ai/api/v1/models?output_modalities=image')
        try:
            model = next(item for item in catalogue['data'] if item['id'] == self.model)
            if 'image' not in model['architecture']['output_modalities']:
                raise ValueError()
        except Exception:
            raise ProviderError('unsupported_model') from None

    async def generate(self, request):
        await self.validate_model()
        await validate_personal_key(self)
        callback = getattr(self, 'before_send', None)
        if callback:
            await callback()
        result = await self.json_request('POST', 'https://openrouter.ai/api/v1/images',
            headers={'Authorization': 'Bearer ' + self.api_key},
            body={'model': self.model, 'prompt': request.prompt, 'n': 1,
                  'size': f'{request.width}x{request.height}', 'response_format': 'b64_json'})
        try:
            cost = Decimal(str(result['usage']['cost']))
            if not cost.is_finite() or cost < 0:
                raise ValueError()
        except Exception:
            raise ProviderError('cost_unknown') from None
        try:
            content = self.decoded(result['data'][0]['b64_json'])
            return ImageResult(finish_image(content, request), 'image/png', self.name, self.model, cost)
        except Exception as exc:
            error = exc if isinstance(exc, ProviderError) else ProviderError('invalid_image')
            error.cost_amount = cost
            error.cost_currency = 'USD'
            raise error from None
