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
        title='Powerwash',
        alt='Powerwash',
        description='Cleaned exterior of house with powerwash',
        width=480,
        height=640,
    ),
    GalleryItem(
        static_path='img/gallery/02-brick-column-before.webp',
        title='Brick Column Before',
        alt='Brick Column Before',
        description='Column before our work was complete',
        width=480,
        height=640,
    ),
    GalleryItem(
        static_path='img/gallery/03-brick-column-after.webp',
        title='Brick Column After',
        alt='Brick Column After',
        description='Repaired brick and concrete',
        width=480,
        height=640,
    ),
    GalleryItem(
        static_path='img/gallery/04-hardwood-floor-install.webp',
        title='Hard Wood Floor',
        alt='Hard Wood Floor',
        description='Installed new hard wood floor',
        width=640,
        height=480,
    ),
    GalleryItem(
        static_path='img/gallery/05-bathroom-tile.webp',
        title='Bathroom',
        alt='Bathroom',
        description='Did tile work for bathroom floor and shower',
        width=640,
        height=480,
    ),
    GalleryItem(
        static_path='img/gallery/06-hardwood-floor-carpet-replacement.webp',
        title='Hard Wood Floor',
        alt='Hard Wood Floor',
        description='Removed carpet and installed wood floor',
        width=640,
        height=480,
    ),
    GalleryItem(
        static_path='img/gallery/07-shower-tile.webp',
        title='Shower',
        alt='Shower',
        description='Did tile work on floor wall and shower floor',
        width=480,
        height=640,
    ),
    GalleryItem(
        static_path='img/gallery/08-brick-powerwash-patio.webp',
        title='Powerwash',
        alt='Powerwash',
        description='Did full powerwash of brick wall and patio',
        width=640,
        height=480,
    ),
    GalleryItem(
        static_path='img/gallery/09-closet-shelves.webp',
        title='Closet',
        alt='Closet',
        description='Installed closet shelves',
        width=900,
        height=1200,
    ),
)
