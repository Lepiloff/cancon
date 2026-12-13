from decimal import Decimal

import pytest
from django.utils.translation import override

from apps.strains.factories import StrainFactory
from apps.strains.leafly_import import LeaflyParser


@pytest.mark.django_db
@pytest.mark.parametrize('rating', [Decimal('0.0'), Decimal('0.5'), None])
def test_structured_data_omits_aggregate_rating_outside_scale(rating):
    strain = StrainFactory.create(rating=rating)

    with override('es'):
        data = strain.structured_data

    assert 'aggregateRating' not in data


@pytest.mark.django_db
@pytest.mark.parametrize('rating', [Decimal('1.0'), Decimal('4.5'), Decimal('5.0')])
def test_structured_data_keeps_aggregate_rating_inside_scale(rating):
    strain = StrainFactory.create(rating=rating)

    with override('es'):
        data = strain.structured_data

    assert data['aggregateRating']['ratingValue'] == str(rating)


@pytest.mark.parametrize(
    'raw, expected',
    [
        (Decimal('0.0'), None),
        (Decimal('5.1'), None),
        (None, None),
        (Decimal('1.0'), Decimal('1.0')),
        (Decimal('4.6'), Decimal('4.6')),
    ],
)
def test_leafly_parser_normalize_rating(raw, expected):
    assert LeaflyParser()._normalize_rating(raw) == expected
