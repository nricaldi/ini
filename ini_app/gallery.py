"""Static metadata for the INI Services project gallery."""

from dataclasses import dataclass


@dataclass(frozen=True)
class GalleryItem:
    static_path: str
    title: str
    alt: str
    description: str
    width: int
    height: int


GALLERY_IMAGES = (
    GalleryItem(
        static_path='img/gallery/01-powerwash-exterior.webp',
        title='Exterior House Powerwashing',
        alt='INI Services powerwashing the painted brick chimney and exterior siding of a house',
        description='Cleaned the exterior of a house with powerwashing.',
        width=480,
        height=640,
    ),
    GalleryItem(
        static_path='img/gallery/02-brick-column-before.webp',
        title='Brick Column Repair (Before)',
        alt='Damaged brick and concrete column before repair work by INI Services',
        description='Brick and concrete column before repair work began.',
        width=480,
        height=640,
    ),
    GalleryItem(
        static_path='img/gallery/03-brick-column-after.webp',
        title='Brick Column Repair (After)',
        alt='Completed brick and concrete column repair by INI Services',
        description='Repaired brick and concrete column after restoration.',
        width=480,
        height=640,
    ),
    GalleryItem(
        static_path='img/gallery/04-hardwood-floor-install.webp',
        title='Hardwood Floor Installation',
        alt='Newly installed hardwood flooring in an interior room by INI Services',
        description='Installed a new hardwood floor in an interior room.',
        width=640,
        height=480,
    ),
    GalleryItem(
        static_path='img/gallery/05-bathroom-tile.webp',
        title='Bathroom Floor and Shower Tile',
        alt='Completed bathroom floor and walk-in shower tile installation by INI Services',
        description='Completed tile work for the bathroom floor and shower.',
        width=640,
        height=480,
    ),
    GalleryItem(
        static_path='img/gallery/06-hardwood-floor-carpet-replacement.webp',
        title='Carpet Removal and Wood Floor Install',
        alt='Interior living area after carpet removal and wood floor installation by INI Services',
        description='Removed carpet and installed a new wood floor.',
        width=640,
        height=480,
    ),
    GalleryItem(
        static_path='img/gallery/07-shower-tile.webp',
        title='Shower Wall and Floor Tile',
        alt='Tiled shower walls, built-in bench, and shower floor installed by INI Services',
        description='Completed tile work on the shower walls and shower floor.',
        width=480,
        height=640,
    ),
    GalleryItem(
        static_path='img/gallery/08-brick-powerwash-patio.webp',
        title='Brick Wall and Patio Powerwashing',
        alt='INI Services powerwashing an exterior brick wall and patio area',
        description='Completed a full powerwash of the brick wall and patio.',
        width=640,
        height=480,
    ),
    GalleryItem(
        static_path='img/gallery/09-closet-shelves.webp',
        title='Closet Shelving Installation',
        alt='Built-in white closet shelves installed by INI Services',
        description='Installed closet shelves for organized storage.',
        width=900,
        height=1200,
    ),
)
