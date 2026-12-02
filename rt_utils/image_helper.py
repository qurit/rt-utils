import os
import warnings
from typing import List, Union
from enum import IntEnum

import cv2 as cv
import numpy as np
from pydicom import dcmread
from pydicom.dataset import Dataset
from pydicom.sequence import Sequence

from rt_utils import multiframe
from rt_utils.utils import ROIData, SOPClassUID


def load_sorted_image_series(
    dicom_series: Union[str, os.PathLike, List[Dataset]],
    force: bool = False,
) -> List[Dataset]:
    """
    Load a DICOM image series and return its slices in ascending spatial order.

    Accepts a path to a directory of DICOM files, a path to a single DICOM
    file, or a list of datasets already read into memory with pydicom.

    A multi-frame image, such as a reconstructed SPECT stored as one NM file
    or an Enhanced CT, MR or PET, is split into one slice per frame, so a
    series held in a single file is read the same way as one held in a file
    per slice. See rt_utils.multiframe.

    ``force`` is passed to pydicom when reading from a path, so that files
    without the standard preamble or file meta can still be read. It has no
    effect on datasets supplied directly.

    The given list is not reordered in place; sorting is applied to a copy, so
    the caller's list keeps whatever order it had.
    """
    if isinstance(dicom_series, (str, os.PathLike)):
        series_data = load_dcm_images_from_path(dicom_series, force=force)
    else:
        series_data = multiframe.expand_datasets(dicom_series)

    if len(series_data) == 0:
        raise Exception("No DICOM Images found in input path")

    series_data = drop_repeated_instances(series_data)

    # Sort slices in ascending order. In-memory datasets are sorted by the same
    # key as files read from disk, so both inputs produce identical ordering.
    series_data.sort(key=get_slice_position, reverse=False)

    reject_slices_sharing_a_position(series_data)

    return series_data


def drop_repeated_instances(series_data: List[Dataset]) -> List[Dataset]:
    """Keep one copy of each SOPInstanceUID.

    A directory tree is walked in full, so a series that also exists in a
    backup folder, an export alongside the original, or a nested copy is read
    more than once. Each copy is the same image, so the stack came out a
    whole multiple too long and every mask was then rejected for having the
    wrong number of layers.

    A slice with no SOPInstanceUID cannot be compared and is kept.

    Every frame of a multi-frame image carries the SOPInstanceUID of the file
    it came from, since the identifier belongs to the instance and not to the
    frame. The frame number is part of the identity here, so splitting one
    SPECT file into its slices does not collapse the volume to a single
    slice.
    """
    seen = set()
    unique = []
    for series_slice in series_data:
        identifier = getattr(series_slice, "SOPInstanceUID", None)
        frame_number = multiframe.get_frame_number(series_slice)
        if frame_number is not None:
            identifier = (identifier, frame_number)
        if identifier is not None:
            if identifier in seen:
                continue
            seen.add(identifier)
        unique.append(series_slice)

    return unique


# Two slice positions closer together than this are treated as the same
# location. Slice spacing is given in millimetres and no real series steps by
# a micron, so this only absorbs floating point noise.
POSITION_TOLERANCE_MM = 1e-3


def reject_slices_sharing_a_position(series_data: List[Dataset]) -> None:
    """Refuse a set of images that is not a single stack.

    Every slice must occupy its own position along the slice normal. Two
    different images at one position means the input holds more than one
    volume: separate acquisitions, echoes or phases gathered in one folder,
    or two series that happen to overlap.

    Such input used to be stacked into a single axis, so a 128 slice scan
    acquired twice became a 256 slice series. The mask then had to be built
    against a volume that does not exist, and contours were attached to
    whichever of the two images sorted first.

    The series must already be sorted, so equal positions are adjacent.
    """
    for previous, current in zip(series_data, series_data[1:]):
        gap = abs(get_slice_position(current) - get_slice_position(previous))
        if gap > POSITION_TOLERANCE_MM:
            continue

        raise Exception(
            "Input contains more than one image at the same slice position "
            f"({get_slice_position(current):.4f} mm along the slice normal): "
            f"{getattr(previous, 'SOPInstanceUID', '<unknown>')} and "
            f"{getattr(current, 'SOPInstanceUID', '<unknown>')}. "
            "rt-utils builds one 3D volume, so each position must appear "
            "once. This usually means the input holds several acquisitions, "
            "echoes or phases, or more than one series; select a single "
            "series before loading it."
        )


def load_dcm_images_from_path(
    dicom_series_path: str, force: bool = False
) -> List[Dataset]:
    """Read every file under a path that belongs to an image series.

    The path may name a directory, which is walked in full, or a single DICOM
    file. A single file is worth naming directly because a whole series can
    live in one: a reconstructed SPECT is one NM file holding every slice.

    A file is part of the series when it carries pixel data and states its
    orientation in the patient. Screenshots, secondary captures, reports and
    dose maps stored beside the images carry no ImageOrientationPatient, so
    they are not slices of the series; they used to be sorted into the stack
    and fail later with "'FileDataset' object has no attribute
    'ImageOrientationPatient'".

    A multi-frame image is the exception to that test. It states its geometry
    per frame, or once for the whole stack in a place of its own, so it has no
    ImageOrientationPatient at the top level and was dropped here as though it
    were not an image at all. Such a file is split into its frames instead.

    A multi-frame file whose frames are not slices of one volume, SPECT
    projections being the common case, is skipped with a warning when the path
    holds a usable series as well, since a study folder may hold both. When it
    is all the path holds, it raises instead: the reason it cannot be used is
    worth more than "No DICOM Images found in input path".

    ImagePositionPatient is deliberately not part of this test. A file that
    is a slice but omits it must raise and say so, rather than be dropped
    from the series as though it were never there; see
    require_image_position_patient.

    ``force`` is passed to pydicom's dcmread. It allows files without the
    standard preamble or file meta to be read, which some equipment and some
    anonymisation tools produce. It is off by default because it also causes
    unrelated files to be parsed rather than skipped; the attribute checks
    above are what stop those being taken for slices.
    """
    series_data = []
    images_without_orientation = 0
    unusable_multiframes = []
    for path in walk_dicom_files(dicom_series_path):
        try:
            ds = dcmread(path, force=force)
        except Exception:
            # Not a valid DICOM file
            continue

        if not has_pixel_data(ds):
            continue

        if multiframe.is_multiframe(ds):
            try:
                series_data.extend(multiframe.expand(ds))
            except Exception as error:
                unusable_multiframes.append(error)
            continue

        if not hasattr(ds, "ImageOrientationPatient"):
            images_without_orientation += 1
            continue

        series_data.append(ds)

    if unusable_multiframes:
        if not series_data:
            raise unusable_multiframes[0]

        for error in unusable_multiframes:
            warnings.warn(
                f"Skipped a multi-frame image under '{dicom_series_path}' "
                f"while loading the series: {error}"
            )

    if not series_data and images_without_orientation:
        raise Exception(
            f"Found {images_without_orientation} image(s) under "
            f"'{dicom_series_path}', but none has an Image Orientation "
            "(Patient) attribute, so none can be placed in the patient. "
            "This is what a folder of secondary captures, screenshots or "
            "reports looks like; an image series states its orientation."
        )

    return series_data


def walk_dicom_files(dicom_series_path) -> List[str]:
    """Every file to try reading, for a path naming a directory or a file."""
    if os.path.isfile(dicom_series_path):
        return [str(dicom_series_path)]

    paths = []
    for root, _, files in os.walk(dicom_series_path):
        for file in files:
            paths.append(os.path.join(root, file))

    return paths


PIXEL_DATA_ELEMENTS = ("PixelData", "FloatPixelData", "DoubleFloatPixelData")


def has_pixel_data(ds: Dataset) -> bool:
    """Whether a dataset carries pixel data, without decoding it.

    This asks only whether the element is present. Reading ``pixel_array``
    instead would decode every slice in the directory merely to decide
    whether each file is an image, and would then exclude a perfectly good
    series whenever the pixels could not be decoded: a compressed transfer
    syntax with no handler installed, or a file with no file meta and so no
    stated transfer syntax. Either made a whole series invisible, reported as
    "No DICOM Images found in input path".

    Nothing here needs the pixel values. Contours are derived entirely from
    the geometry: Rows, Columns, PixelSpacing, ImageOrientationPatient and
    ImagePositionPatient.
    """
    return any(element in ds for element in PIXEL_DATA_ELEMENTS)


def get_contours_coords(roi_data: ROIData, series_data):
    series_contours = []
    for i, series_slice in enumerate(series_data):
        mask_slice = roi_data.mask[:, :, i]

        # Do not add ROI's for blank slices
        if np.sum(mask_slice) == 0:
            series_contours.append([])
            continue

        # Create pin hole mask if specified
        if roi_data.use_pin_hole:
            mask_slice = create_pin_hole_mask(mask_slice, roi_data.approximate_contours)

        # Get contours from mask
        contours, _ = find_mask_contours(
            mask_slice,
            roi_data.approximate_contours,
            contour_mode=roi_data.contour_mode,
            scaling_factor=roi_data.scaling_factor,
        )
        validate_contours(contours)

        # Each slice is positioned from its own ImagePositionPatient rather
        # than from the first slice plus i * average spacing. The two agree
        # only when the series is evenly spaced; where it is not, the average
        # places the contour on neither the slice it came from nor any other.
        transformation_matrix = get_pixel_to_patient_transformation_matrix(
            series_data, origin_slice=series_slice
        )

        # Format for DICOM
        formatted_contours = []
        for contour in contours:
            # The origin is this slice, so the index into the stack is 0.
            contour = np.concatenate(
                (np.array(contour), np.zeros((len(contour), 1))), axis=1
            )

            transformed_contour = apply_transformation_to_3d_points(
                contour, transformation_matrix
            )
            dicom_formatted_contour = np.ravel(transformed_contour).tolist()
            formatted_contours.append(dicom_formatted_contour)

        series_contours.append(formatted_contours)

    return series_contours


def find_mask_contours(
    mask: np.ndarray,
    approximate_contours: bool,
    contour_mode: str = "voxel_center",
    scaling_factor: int = 1,
):
    """Trace contours of a mask, in that mask's own coordinates.

    ``scaling_factor`` is greater than one when the mask has been upscaled by
    smoothing. Coordinates are divided by it so the contour is expressed on
    the original image grid, at sub-voxel precision.
    """
    if contour_mode == "voxel_edge":
        contours = [polygon.tolist() for polygon in mask_to_edge_polygons(mask)]
        hierarchy = np.full((len(contours), 4), -1, dtype=np.int32)
        return _rescale_contours(contours, scaling_factor), hierarchy
    if contour_mode != "voxel_center":
        raise ValueError(
            f"Invalid contour mode '{contour_mode}'. Expected one of "
            "['voxel_center', 'voxel_edge']."
        )

    approximation_method = (
        cv.CHAIN_APPROX_SIMPLE if approximate_contours else cv.CHAIN_APPROX_NONE
    )
    contours, hierarchy = cv.findContours(
        mask.astype(np.uint8), cv.RETR_TREE, approximation_method
    )
    # Format extra array out of data
    contours = list(
        contours
    )  # Open-CV updated contours to be a tuple so we convert it back into a list here
    for i, contour in enumerate(contours):
        contours[i] = [[pos[0][0], pos[0][1]] for pos in contour]
    hierarchy = hierarchy[0]  # Format extra array out of data

    return _rescale_contours(contours, scaling_factor), hierarchy


def _rescale_contours(contours, scaling_factor: int):
    """Map contour coordinates from an upscaled mask back to the image grid.

    Kronecker upscaling splits pixel ``i`` (covering ``[i - 0.5, i + 0.5]``)
    into sub-pixels ``i * s .. i * s + s - 1`` (covering
    ``[i * s - 0.5, i * s + s - 0.5]``), so an upscaled coordinate ``u`` maps
    back to ``(u - (s - 1) / 2) / s``. Dividing by ``s`` alone shifts every
    contour by ``+(s - 1) / (2 * s)`` voxels along both axes.
    """
    if scaling_factor == 1:
        return contours

    offset = (scaling_factor - 1) / 2.0
    return [
        [
            [
                (point[0] - offset) / scaling_factor,
                (point[1] - offset) / scaling_factor,
            ]
            for point in contour
        ]
        for contour in contours
    ]


def mask_to_edge_polygons(mask: np.ndarray) -> List[np.ndarray]:
    """Trace polygons on the outer edges of foreground mask voxels.

    Returned vertices use OpenCV's ``(x, y)`` ordering and half-integer
    coordinates. Each foreground pixel is treated as a unit square centred on
    its integer index, so the result describes the complete voxel footprint.
    """
    foreground = np.ascontiguousarray(mask, dtype=bool)
    if foreground.ndim != 2:
        raise ValueError("Mask must be two dimensional")

    rows, columns = foreground.shape
    padded = np.zeros((rows + 2, columns + 2), dtype=bool)
    padded[1:-1, 1:-1] = foreground
    cells = padded[1:-1, 1:-1]

    neighbours = (
        padded[:-2, 1:-1],
        padded[1:-1, 2:],
        padded[2:, 1:-1],
        padded[1:-1, :-2],
    )
    offsets = (
        (-0.5, -0.5, 0.5, -0.5),
        (0.5, -0.5, 0.5, 0.5),
        (0.5, 0.5, -0.5, 0.5),
        (-0.5, 0.5, -0.5, -0.5),
    )

    edges = {}
    for neighbour, (start_x, start_y, end_x, end_y) in zip(neighbours, offsets):
        for row, column in zip(*np.nonzero(cells & ~neighbour)):
            start = (column + start_x, row + start_y)
            end = (column + end_x, row + end_y)
            edges.setdefault(start, []).append(end)

    polygons = []
    while edges:
        start = next(iter(edges))
        current = start
        points = [start]
        while True:
            ends = edges.get(current)
            if not ends:
                break
            if len(ends) > 1:
                ends.sort(
                    key=lambda end: np.arctan2(end[1] - current[1], end[0] - current[0])
                )
            current = ends.pop(0)
            if not ends:
                del edges[points[-1]]
            if current == start:
                break
            points.append(current)

        polygon = remove_collinear_points(np.asarray(points, dtype=float))
        if len(polygon) >= 3:
            polygons.append(polygon)
    return polygons


def remove_collinear_points(polygon: np.ndarray) -> np.ndarray:
    """Remove intermediate vertices from straight polygon segments."""
    if len(polygon) < 3:
        return polygon

    keep = []
    for index, point in enumerate(polygon):
        previous = polygon[(index - 1) % len(polygon)]
        following = polygon[(index + 1) % len(polygon)]
        first = point - previous
        second = following - point
        cross_product = first[0] * second[1] - first[1] * second[0]
        if abs(cross_product) > 1e-9 or float(first @ second) < 0:
            keep.append(point)
    return np.asarray(keep, dtype=float)


def create_pin_hole_mask(mask: np.ndarray, approximate_contours: bool):
    """
    Creates masks with pin holes added to contour regions with holes.
    This is done so that a given region can be represented by a single contour.
    """

    contours, hierarchy = find_mask_contours(mask, approximate_contours)
    pin_hole_mask = mask.copy()

    # Iterate through the hierarchy, for child nodes, draw a line upwards from the first point
    for i, array in enumerate(hierarchy):
        parent_contour_index = array[Hierarchy.parent_node]
        if parent_contour_index == -1:
            continue  # Contour is not a child

        child_contour = contours[i]

        line_start = tuple(child_contour[0])

        pin_hole_mask = draw_line_upwards_from_point(
            pin_hole_mask, line_start, fill_value=0
        )
    return pin_hole_mask


def draw_line_upwards_from_point(
    mask: np.ndarray, start, fill_value: int
) -> np.ndarray:
    line_width = 2
    end = (start[0], start[1] - 1)
    mask = mask.astype(np.uint8)  # Type that OpenCV expects
    # Draw one point at a time until we hit a point that already has the desired value.
    # OpenCV points are (x, y) = (column, row), while the mask is indexed
    # (row, column), so the two are swapped when sampling it.
    while mask[end[1], end[0]] != fill_value:
        cv.line(mask, start, end, fill_value, line_width)

        # Update start and end to the next positions
        start = end
        end = (start[0], start[1] - line_width)
    return mask.astype(bool)


def validate_contours(contours: list):
    if len(contours) == 0:
        raise Exception(
            "Unable to find contour in non empty mask, please check your mask formatting"
        )


def pixel_polygons_to_patient_coordinates(
    polygons: List[List[List[float]]], series_data
) -> List[List[List[float]]]:
    """Convert polygons given on the image grid into patient-space millimetres.

    Each polygon is a list of ``[column, row, slice_index]`` points. The slice
    index selects which slice the point lies on; it is not a millimetre value.

    Converting rather than rasterising means the polygon is preserved exactly,
    instead of being turned into a mask and traced back.
    """
    converted = []
    for polygon in polygons:
        if len(polygon) == 0:
            raise ValueError("A polygon must contain at least one point")

        points = np.asarray(polygon, dtype=float)
        if points.ndim != 2 or points.shape[1] != 3:
            raise ValueError(
                "Each polygon point must be [column, row, slice_index]; "
                f"got an array of shape {points.shape}"
            )

        slice_indices = points[:, 2]
        if not np.all(slice_indices == slice_indices[0]):
            raise ValueError(
                "All points of a polygon must lie on one slice; "
                f"got slice indices {sorted(set(slice_indices.tolist()))}"
            )

        index = int(round(float(slice_indices[0])))
        if not 0 <= index < len(series_data):
            raise ValueError(
                f"Slice index {index} is outside the series, which has "
                f"{len(series_data)} slice(s)"
            )

        # Positioned from the slice the polygon names, so uneven spacing
        # cannot move it.
        transformation_matrix = get_pixel_to_patient_transformation_matrix(
            series_data, origin_slice=series_data[index]
        )
        points = points.copy()
        points[:, 2] = 0
        converted.append(
            apply_transformation_to_3d_points(points, transformation_matrix).tolist()
        )

    return converted


def require_image_position_patient(series_slice: Dataset):
    """Return a slice's ImagePositionPatient, or explain why it cannot continue.

    ImagePositionPatient is Type 1 for the image modalities rt-utils reads:
    required, and required to have a value. It is also what every contour
    coordinate is computed from, so it cannot be given a default. Substituting
    an origin would place the whole ROI somewhere else in the patient and
    still produce an RTStruct that looks valid.
    """
    position = getattr(series_slice, "ImagePositionPatient", None)
    if position is None or len(position) != 3:
        raise AttributeError(
            "Slice "
            f"{getattr(series_slice, 'SOPInstanceUID', '<unknown>')} has no "
            "usable ImagePositionPatient. It is a required element and every "
            "contour coordinate is derived from it, so it cannot be defaulted "
            "without placing the ROI at the wrong position in the patient."
        )

    return position


def get_pixel_to_patient_transformation_matrix(series_data, origin_slice=None):
    """
    https://nipy.org/nibabel/dicom/dicom_orientation.html

    ``origin_slice`` selects the slice whose ImagePositionPatient is used as
    the origin, and so which slice index 0 refers to. It defaults to the first
    slice of the series, making the third column step between slices by the
    average spacing.

    Passing the slice a contour actually lies on, and giving that contour a
    slice index of 0, removes the dependence on that average. The average is
    only equal to the real step when the slices are evenly spaced.
    """

    first_slice = origin_slice if origin_slice is not None else series_data[0]

    offset = np.array(require_image_position_patient(first_slice))
    row_spacing, column_spacing = first_slice.PixelSpacing
    slice_spacing = get_spacing_between_slices(series_data)
    row_direction, column_direction, slice_direction = get_slice_directions(first_slice)

    mat = np.identity(4, dtype=np.float32)
    # The following might appear counter-intuitive, i.e. multiplying the row direction with the column spacing and vice-versa
    # But is the correct way to create the transformation matrix, see https://nipy.org/nibabel/dicom/dicom_orientation.html
    mat[:3, 0] = row_direction * column_spacing
    mat[:3, 1] = column_direction * row_spacing
    mat[:3, 2] = slice_direction * slice_spacing
    mat[:3, 3] = offset

    return mat


def get_patient_to_pixel_transformation_matrix(series_data, origin_slice=None):
    """The inverse of get_pixel_to_patient_transformation_matrix.

    ``origin_slice`` has the same meaning: the slice that pixel coordinates
    are measured from.
    """
    first_slice = origin_slice if origin_slice is not None else series_data[0]

    offset = np.array(require_image_position_patient(first_slice))
    row_spacing, column_spacing = first_slice.PixelSpacing
    slice_spacing = get_spacing_between_slices(series_data)
    row_direction, column_direction, slice_direction = get_slice_directions(first_slice)

    # M = [ rotation&scaling   translation ]
    #     [        0                1      ]
    #
    # inv(M) = [ inv(rotation&scaling)   -inv(rotation&scaling) * translation ]
    #          [          0                                1                  ]

    # The following might appear counter-intuitive, i.e. dividing the row direction with the column spacing and vice-versa
    # But is the correct way to create the inverse transformation matrix, see https://nipy.org/nibabel/dicom/dicom_orientation.html
    linear = np.identity(3, dtype=np.float32)
    linear[0, :3] = row_direction / column_spacing
    linear[1, :3] = column_direction / row_spacing
    linear[2, :3] = slice_direction / slice_spacing

    mat = np.identity(4, dtype=np.float32)
    mat[:3, :3] = linear
    mat[:3, 3] = offset.dot(-linear.T)

    return mat


def apply_transformation_to_3d_points(
    points: np.ndarray, transformation_matrix: np.ndarray
):
    """
    * Augment each point with a '1' as the fourth coordinate to allow translation
    * Multiply by a 4x4 transformation matrix
    * Throw away added '1's
    """
    vec = np.concatenate((points, np.ones((points.shape[0], 1))), axis=1)
    return vec.dot(transformation_matrix.T)[:, :3]


def get_slice_position(series_slice: Dataset):
    _, _, slice_direction = get_slice_directions(series_slice)
    return np.dot(slice_direction, require_image_position_patient(series_slice))


def get_slice_directions(series_slice: Dataset):
    orientation = series_slice.ImageOrientationPatient
    row_direction = np.array(orientation[:3])
    column_direction = np.array(orientation[3:])
    slice_direction = np.cross(row_direction, column_direction)

    if not np.allclose(
        np.dot(row_direction, column_direction), 0.0, atol=1e-3
    ) or not np.allclose(np.linalg.norm(slice_direction), 1.0, atol=1e-3):
        raise Exception("Invalid Image Orientation (Patient) attribute")

    return row_direction, column_direction, slice_direction


def get_spacing_between_slices(series_data):
    if len(series_data) > 1:
        first = get_slice_position(series_data[0])
        last = get_slice_position(series_data[-1])
        return (last - first) / (len(series_data) - 1)

    # Return nonzero value for one slice just to make the transformation matrix invertible
    return 1.0


MATCH_BY_SOP_INSTANCE_UID = "sop_instance_uid"
MATCH_BY_POSITION = "position"
SLICE_MATCHING_STRATEGIES = (MATCH_BY_SOP_INSTANCE_UID, MATCH_BY_POSITION)


def contour_slice_position(contour: Dataset, series_data) -> float:
    """Where a contour sits along the slice normal, in millimetres."""
    _, _, slice_direction = get_slice_directions(series_data[0])
    first_point = np.asarray(contour.ContourData[:3], dtype=float)
    return float(np.dot(slice_direction, first_point))


def group_contours_by_slice(series_data, contour_sequence: Sequence, match_by: str):
    """Decide which slice each contour belongs to.

    By SOPInstanceUID, a contour names its slice outright, which is what
    DICOM intends and is unambiguous. By position, a contour goes to the
    slice nearest its own location along the slice normal, which is the only
    thing left when the identifiers do not line up, most often because the
    images were re-written by an anonymiser after the structures were drawn.
    """
    if match_by not in SLICE_MATCHING_STRATEGIES:
        raise ValueError(
            f"Invalid slice matching strategy '{match_by}'. Expected one of "
            f"{list(SLICE_MATCHING_STRATEGIES)}."
        )

    grouped = {index: [] for index in range(len(series_data))}

    if match_by == MATCH_BY_SOP_INSTANCE_UID:
        for index, series_slice in enumerate(series_data):
            grouped[index] = get_slice_contours(series_slice, contour_sequence)
        return grouped

    positions = np.array([get_slice_position(s) for s in series_data], dtype=float)
    for contour in contour_sequence:
        if not getattr(contour, "ContourData", None):
            continue
        distances = np.abs(positions - contour_slice_position(contour, series_data))
        grouped[int(np.argmin(distances))].append(contour)

    return grouped


def create_series_mask_from_contour_sequence(
    series_data,
    contour_sequence: Sequence,
    match_by: str = MATCH_BY_SOP_INSTANCE_UID,
):
    mask = create_empty_series_mask(series_data)
    grouped = group_contours_by_slice(series_data, contour_sequence, match_by)

    if len(contour_sequence) and not any(grouped.values()):
        raise Exception(
            f"None of this ROI's {len(contour_sequence)} contour(s) could be "
            "matched to a slice of the input series, so the mask would be "
            "empty. Every contour names the image it was drawn on by "
            "ReferencedSOPInstanceUID, and none of those images is in this "
            "series. Usually this means the series given is not the one the "
            "structures were drawn on, or the images were re-written after "
            "the structures were made, since anonymisation tools regenerate "
            "SOPInstanceUIDs, which breaks the link while leaving the "
            "geometry intact. In that second case, pass "
            'match_by="position" to match each contour to the nearest slice '
            "instead."
        )

    # Iterate through each slice of the series, If it is a part of the contour, add the contour mask
    for i, series_slice in enumerate(series_data):
        slice_contours = grouped[i]
        if len(slice_contours):
            # Measured from this slice's own origin, so an unevenly spaced
            # series does not shift the contour within the slice.
            transformation_matrix = get_patient_to_pixel_transformation_matrix(
                series_data, origin_slice=series_slice
            )
            mask[:, :, i] = get_slice_mask_from_slice_contours(
                series_slice, slice_contours, transformation_matrix
            )
    return mask


def get_slice_contours(series_slice: Dataset, contour_sequence: Sequence):
    """The contours drawn on one slice, as whole datasets.

    The dataset is kept rather than just its ContourData because
    ContourGeometricType decides how the contour is rasterised: a closed
    contour bounds a region, an open one is a path with no interior.

    A frame of a multi-frame image shares its SOPInstanceUID with every other
    frame of the same file, so the identifier alone names the file rather than
    the slice. Referenced Frame Number is what distinguishes them, and a
    contour that names a frame belongs only to that frame.
    """
    slice_contours = []

    # Traverse through sequence data and get all contour data pertaining to the given slice
    for contour in contour_sequence:
        for contour_image in contour.ContourImageSequence:
            if contour_image.ReferencedSOPInstanceUID != series_slice.SOPInstanceUID:
                continue
            if not referenced_frame_matches(contour_image, series_slice):
                continue

            slice_contours.append(contour)

    return slice_contours


def referenced_frame_matches(contour_image: Dataset, series_slice: Dataset) -> bool:
    """Whether a contour's Referenced Frame Number names this slice.

    A contour drawn on a single-frame image names no frame, and a structure
    set written before frames were understood names none either. Both are
    taken to mean the whole image, which is the only reading available and is
    what keeps older structure sets loading.
    """
    referenced_frames = getattr(contour_image, "ReferencedFrameNumber", None)
    if referenced_frames in (None, ""):
        return True

    frame_number = multiframe.get_frame_number(series_slice)
    if frame_number is None:
        return True

    if isinstance(referenced_frames, (str, int, float)):
        referenced_frames = [referenced_frames]

    return any(int(frame) == frame_number for frame in referenced_frames)


def get_slice_contour_data(series_slice: Dataset, contour_sequence: Sequence):
    """The ContourData of the contours drawn on one slice."""
    return [
        contour.ContourData
        for contour in get_slice_contours(series_slice, contour_sequence)
    ]


# Contours are rasterised at this multiple of the image resolution, then read
# back at the positions corresponding to voxel centres. cv2.fillPoly fills
# vertex to vertex inclusive, so rasterising at image resolution adds a row and
# column whenever a contour runs along voxel boundaries rather than centres.
CONTOUR_SUPERSAMPLE = 2


OPEN_GEOMETRIC_TYPES = ("OPEN_PLANAR", "OPEN_NONPLANAR")


def get_slice_mask_from_slice_contours(
    series_slice: Dataset, slice_contours, transformation_matrix: np.ndarray
):
    """Rasterise a slice's contours into a binary mask.

    A voxel is set when its centre lies inside a closed contour. Polygons are
    filled at CONTOUR_SUPERSAMPLE times the image resolution and then sampled
    at the voxel centres, because cv2.fillPoly treats its vertices as
    inclusive: a contour tracing voxel boundaries would otherwise gain a row
    and a column.

    ContourGeometricType decides what a contour means. OPEN_PLANAR and
    OPEN_NONPLANAR are paths with no interior, so they are drawn as
    polylines. Filling them instead closes the path and claims everything
    between its ends: a C-shaped applicator channel of about 65 voxels came
    back as a solid block of 579.

    Contours of one or two points describe no area either, so they are drawn
    directly at image resolution as a point and a line.
    """
    slice_mask = create_empty_slice_mask(series_slice).astype(np.uint8)
    scale = CONTOUR_SUPERSAMPLE
    supersampled_polygons = []

    for contour in slice_contours:
        contour_coords = getattr(contour, "ContourData", contour)
        geometric_type = getattr(contour, "ContourGeometricType", "CLOSED_PLANAR")
        reshaped_contour_data = np.reshape(
            contour_coords, [len(contour_coords) // 3, 3]
        )
        translated_contour_data = apply_transformation_to_3d_points(
            reshaped_contour_data, transformation_matrix
        )
        points = translated_contour_data[:, :2]
        polygon = np.around([points]).astype(np.int32)
        polygon = np.array(polygon).squeeze()

        num_points = len(reshaped_contour_data)

        if num_points == 1:
            # Single point contour - set exactly the one voxel it names.
            # radius=0 paints a single pixel; radius=1 would paint five and
            # inflate the smallest ROIs (fiducials, seeds, reference points).
            point = tuple(polygon.flatten()[:2])
            cv.circle(slice_mask, point, radius=0, color=1, thickness=-1)
        elif num_points == 2:
            # Two point contour - draw a line
            pt1 = tuple(polygon[0])
            pt2 = tuple(polygon[1])
            cv.line(slice_mask, pt1, pt2, color=1, thickness=1)
        elif geometric_type in OPEN_GEOMETRIC_TYPES:
            # An open contour is a path, not a boundary. Drawn at image
            # resolution: a path has no interior to sample more finely.
            cv.polylines(slice_mask, [polygon], isClosed=False, color=1, thickness=1)
        else:
            supersampled_polygons.append(np.around(points * scale).astype(np.int32))

    if supersampled_polygons:
        supersampled = np.zeros(
            (slice_mask.shape[0] * scale, slice_mask.shape[1] * scale), dtype=np.uint8
        )
        cv.fillPoly(img=supersampled, pts=supersampled_polygons, color=1)
        # Voxel centre i sits at supersampled coordinate i * scale.
        np.maximum(slice_mask, supersampled[::scale, ::scale], out=slice_mask)

    return slice_mask


def get_slice_mask_from_slice_contour_data(
    series_slice: Dataset, slice_contour_data, transformation_matrix: np.ndarray
):
    """Rasterise raw ContourData, with no geometric type to go on.

    Kept for callers holding ContourData rather than whole contours. Without
    ContourGeometricType every contour is taken to be closed, which is what
    this did before open contours were distinguished.
    """
    return get_slice_mask_from_slice_contours(
        series_slice, slice_contour_data, transformation_matrix
    )


def create_empty_series_mask(series_data):
    """Allocate a mask for a whole series, shaped (Rows, Columns, Slices).

    The in-plane axes are ordered the way pydicom reads ``pixel_array``, so a
    mask indexes the same way as the images it was drawn on. Every coordinate
    this module computes follows the same order: axis 0 is the row index,
    which runs down a column, and axis 1 is the column index, which runs along
    a row.
    """
    ref_dicom_image = series_data[0]
    mask_dims = (
        int(ref_dicom_image.Rows),
        int(ref_dicom_image.Columns),
        len(series_data),
    )
    mask = np.zeros(mask_dims).astype(bool)
    return mask


def create_empty_slice_mask(series_slice):
    """Allocate one slice's mask, shaped (Rows, Columns)."""
    mask_dims = (int(series_slice.Rows), int(series_slice.Columns))
    mask = np.zeros(mask_dims).astype(bool)
    return mask


class Hierarchy(IntEnum):
    """
    Enum class for what the positions in the OpenCV hierarchy array mean
    """

    next_node = 0
    previous_node = 1
    first_child = 2
    parent_node = 3
