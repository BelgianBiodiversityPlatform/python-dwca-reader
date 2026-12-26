"""High-level classes to open and read DarwinCore Archive."""

import os
import tarfile
import tempfile
import xml.etree.ElementTree as ET
import zipfile
from errno import ENOENT
from tempfile import mkdtemp
from typing import Iterator, List, Optional, Dict, Any, IO, Tuple
from xml.etree.ElementTree import Element

import dwca.vendor
from dwca.descriptors import ArchiveDescriptor, DataFileDescriptor, shorten_term
from dwca.exceptions import (
    RowNotFound,
    InvalidArchive,
    InvalidSimpleArchive,
    NotADataFile,
)
from dwca.files import CSVDataFile
from dwca.helpers import remove_tree
from dwca.rows import CoreRow


def _fill_default(values, default):
    """Fill missing cells without replacing recorded values."""
    from pandas import CategoricalDtype, array, to_numeric
    from pandas.api.types import is_numeric_dtype

    missing = values.isna() | values.eq("")
    if not missing.any():
        return values

    if isinstance(values.dtype, CategoricalDtype):
        if default not in values.cat.categories:
            values = values.cat.add_categories([default])
    elif is_numeric_dtype(values.dtype):
        # Validate the XML string against the dtype before assignment.
        # Passing a numeric scalar straight to mask can silently wrap integers.
        if default:
            try:
                value = array([to_numeric(default)], dtype=values.dtype)[0]
                return values.mask(missing, value)
            except (TypeError, ValueError, OverflowError):
                pass
        # Keep incompatible defaults as text alongside the recorded numbers.
        values = values.astype(object)

    return values.mask(missing, default)


class DwCAReader(object):
    """This class is used to represent a Darwin Core Archive as a whole.

    It gives read access to the contained data, to the scientific metadata, ... It supports
    archives with or without Metafile, such as described on page 2 of the `Reference Guide
    to the XML Descriptor <http://www.gbif.jp/v2/pdf/gbif_dwc-a_metafile_en_v1.pdf>`_.

    :param path: path to the Darwin Core Archive (either a zip/tgz file or a directory) to open.
    :type path: str
    :param extensions_to_ignore: path (relative to the archive root) of extension data files to ignore. This will \
    improve speed and memory usage for large archives. Missing files are silently ignored.
    :type extensions_to_ignore: list
    :param tmp_dir: temporary directory to use to uncompress the archive (if needed). If not provided, Python default \
     will be used.
    :type tmp_dir: str
    :param skip_metadata: if `True`, the archive's scientific metadata file is not parsed and the `metadata` \
    attribute stays `None`. This does not affect `source_metadata`, which is still populated either way. Use this \
    to avoid the parsing cost when only the data rows are needed.
    :type skip_metadata: bool

    :raises: :class:`dwca.exceptions.InvalidArchive`
    :raises: :class:`dwca.exceptions.InvalidSimpleArchive`

    Usage::

        from dwca.read import DwCAReader

        dwca = DwCAReader('my_archive.zip')

        # Iterating on core rows is easy:
        for core_row in dwca:
            # core_row is an instance of dwca.rows.CoreRow
            print(core_row)

        # Scientific metadata (EML) is available as an ElementTree.Element object
        print(dwca.metadata)

        # Close the archive to free resources
        dwca.close()

    The archive can also be opened using the `with` statement. This is recommended, since it ensures
    resources will be properly cleaned after usage:

    ::

        from dwca.read import DwCAReader

        with DwCAReader('my-archive.zip') as dwca:
            pass  # Do what you want

        # When leaving the block, resources are automatically freed.

    """

    default_metadata_filename = "EML.xml"
    default_metafile_name = "meta.xml"
    source_metadata_directory = "dataset"

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc_value, exc_traceback):
        self.close()

    def __init__(
        self,
        path: str,
        extensions_to_ignore: List[str] = None,
        tmp_dir: str = None,
        skip_metadata: bool = False,
    ) -> None:
        """Open the Darwin Core Archive."""
        if extensions_to_ignore is None:
            extensions_to_ignore = []
        if tmp_dir is not None:
            if not os.path.exists(tmp_dir):
                os.mkdir(tmp_dir)
            tempfile.tempdir = tmp_dir

        #: The path to the Darwin Core Archive file, as passed to the constructor.
        self.archive_path = path  # type: str
        self._default_iterator = None  # type: Optional[Iterator[CoreRow]]

        if os.path.isdir(
            self.archive_path
        ):  # Archive is a (directly readable) directory
            self._working_directory_path = self.archive_path
            self._directory_to_clean = None  # type: Optional[str]
        else:  # Archive is zipped/tgzipped, we have to extract it first.
            self._directory_to_clean, self._working_directory_path = self._extract()

        #: An :class:`descriptors.ArchiveDescriptor` instance giving access to the archive
        #: descriptor/metafile (``meta.xml``)
        self.descriptor = None  # type: Optional[ArchiveDescriptor]
        self._metafile_handle = None
        try:
            self._metafile_handle = self.open_included_file(self.default_metafile_name)
            self.descriptor = ArchiveDescriptor(
                self._metafile_handle.read(), files_to_ignore=extensions_to_ignore
            )
        except IOError as exc:
            if exc.errno == ENOENT:
                pass

        #: A :class:`xml.etree.ElementTree.Element` instance containing the (scientific) metadata
        #: of the archive, or `None` if the archive has no metadata or if the `skip_metadata` parameter is True.
        self.metadata = None  # type: Optional[Element]
        if not skip_metadata:
            self.metadata = self._parse_metadata_file()  # type: Optional[Element]

        #: If the archive contains source-level metadata (typically, GBIF downloads), this is a dict such as::
        #:
        #:      {'dataset1_UUID': <dataset1 EML> (xml.etree.ElementTree.Element object),
        #:       'dataset2_UUID': <dataset2 EML> (xml.etree.ElementTree.Element object), ...}
        #:
        #: See :doc:`gbif_results` for more details.
        self.source_metadata = self._get_source_metadata()  # type: Dict[str, Element]

        if (
            self.descriptor
        ):  # We have an Archive descriptor that we can use to access data files.
            #: An instance of :class:`dwca.files.CSVDataFile` for the core data file.
            self.core_file = CSVDataFile(
                self._working_directory_path, self.descriptor.core
            )  # type: CSVDataFile

            #: A list of :class:`dwca.files.CSVDataFile`, one entry for each extension data file , sorted by order of
            #: appearance in the Metafile (or an empty list if the archive doesn't use extensions).
            self.extension_files = [
                CSVDataFile(
                    work_directory=self._working_directory_path, file_descriptor=d
                )
                for d in self.descriptor.extensions
            ]  # type: List[CSVDataFile]
        else:  # Archive without descriptor, we'll have to find and inspect the data file
            try:
                datafile_name = self._is_valid_simple_archive()
                descriptor = DataFileDescriptor.make_from_file(
                    os.path.join(self._working_directory_path, datafile_name)
                )

                self.core_file = CSVDataFile(
                    work_directory=self._working_directory_path,
                    file_descriptor=descriptor,
                )
                self.extension_files = []
            except InvalidSimpleArchive:
                msg = "No Metafile was found, but the archive contains multiple files/directories."
                raise InvalidSimpleArchive(msg)

    def _get_source_metadata(self) -> Dict[str, Element]:
        source_metadata = {}  # type: Dict[str, Element]
        source_metadata_dir = os.path.join(
            self._working_directory_path, self.source_metadata_directory
        )

        if os.path.isdir(source_metadata_dir):
            for f in os.listdir(source_metadata_dir):
                if os.path.isfile(os.path.join(source_metadata_dir, f)):
                    dataset_key = os.path.splitext(f)[0]
                    source_metadata[dataset_key] = self._parse_xml_included_file(
                        os.path.join(self.source_metadata_directory, f)
                    )

        return source_metadata

    @property
    def core_file_location(self) -> str:
        """The (relative) path to the core data file.

        Example: `'occurrence.txt'`
        """
        return self.core_file.file_descriptor.file_location

    def pd_read(self, relative_path, **kwargs):
        """Return a `Pandas <https://pandas.pydata.org>`_ \
        `DataFrame <https://pandas.pydata.org/pandas-docs/stable/generated/pandas.DataFrame.html>`_ for the data file \
        located at `relative_path`.

        This method wraps pandas.read_csv() and accept the same keyword arguments. The following arguments will be
        ignored (because they are set appropriately for the data file): `delimiter`, `skiprows`, `header` and `names`.

        :param relative_path: path to the data file (relative to the archive root).
        :type relative_path: str

        :raises: `ImportError` if Pandas is not installed.
        :raises: :class:`dwca.exceptions.NotADataFile` if `relative_path` doesn't designate a valid data file\
        in the archive.

        .. warning::

            You'll need to `install Pandas <http://pandas.pydata.org/pandas-docs/stable/install.html>`_ before using
            this method.

        .. note::

            For a field with a column in the data file, the Metafile default fills empty strings and values
            that Pandas reads as missing. Use `keep_default_na=False` to retain literal codes such as "NA".
            A field with only a default adds a constant column. Defaults are not supported when
            `pandas.read_csv()` returns a `TextFileReader` (e.g. with `chunksize` or `iterator=True`).
        """
        datafile_descriptor = self.get_descriptor_for(
            relative_path
        )  # type: DataFileDescriptor

        if not dwca.vendor._has_pandas:
            raise ImportError("Pandas is missing.")

        from pandas import read_csv
        from pandas.io.parsers import TextFileReader

        kwargs["delimiter"] = datafile_descriptor.fields_terminated_by
        kwargs["skiprows"] = datafile_descriptor.lines_to_ignore
        kwargs["header"] = None
        kwargs["names"] = datafile_descriptor.short_headers

        df_or_textreader = read_csv(
            self.absolute_temporary_path(relative_path), **kwargs
        )

        # A default is a constant only if the field has no column in the data file.
        for field in datafile_descriptor.fields:
            field_default_value = field["default"]
            if field_default_value is not None:
                if isinstance(df_or_textreader, TextFileReader):
                    # I don't see how to assign default values to a TextFileReader, so
                    # this is currently unsupported
                    raise ValueError(
                        "Pandas read_csv() was called with a chunksize or iterator=True, "
                        "and therefore returns a TextFileReader instead of a DataFrame "
                        "which is not supported in combination with default values of "
                        "the archive."
                    )

                column = shorten_term(field["term"])
                if field["index"] is None:
                    df_or_textreader[column] = field_default_value
                elif column in df_or_textreader:
                    df_or_textreader[column] = _fill_default(
                        df_or_textreader[column], field_default_value
                    )

        return df_or_textreader

    def iter_terms(self, terms: List[str]) -> Iterator[Tuple[str, ...]]:
        """Yield one tuple of values per core row, holding `terms` in the order given.

        A faster alternative to iterating over the reader when only a few terms are needed.
        See :meth:`dwca.files.CSVDataFile.iter_terms`.

        Usage::

            for identifier, latitude, longitude in dwca.iter_terms(
                    [qn('occurrenceID'), qn('decimalLatitude'), qn('decimalLongitude')]):
                pass

        The special name "id" requests the core file's id column - the same name used by
        :attr:`dwca.descriptors.DataFileDescriptor.headers`. It resolves even when the
        Metafile declares no ``<field>`` for that column, which is the common case. If the
        core file declares an actual term named "id" (possible in metafile-less archives,
        where terms are raw CSV header names), that declared term takes precedence, which
        matches what `CoreRow.data['id']` already returns.

        :param terms: a list of full term identifiers.
        :raises ValueError: if any of `terms` is not present in the core data file.
        """
        return self.core_file.iter_terms(terms)

    def orphaned_extension_rows(self) -> Dict[str, Dict[str, List[int]]]:
        """Return a dict of the orphaned extension rows.

        Orphaned extension rows are extension rows who reference non-existing core rows. This methods returns a dict
        such as::

         {'description.txt': {u'5': [3, 4], u'6': [5]},
          'vernacularname.txt': {u'7': [4]}}

        Meaning:

            * in `description.txt`, rows at position 3 and 4 reference a core row whose ID is '5', but such a core \
            row doesn't exists. Row at position 5 references an imaginary core row with ID '6'
            * in `vernacularname.txt`, the row at position 4 references an imaginary core row with ID '7'

        """
        indexes = {}

        if len(self.extension_files) > 0:
            temp_ids = {}
            for row in self:
                temp_ids[row.id] = 1
            ids = temp_ids.keys()

            for extension in self.extension_files:
                coreid_index = dict(
                    (k, v.tolist()) for k, v in extension.coreid_index.items()
                )
                for id in ids:
                    coreid_index.pop(id, None)
                indexes[extension.file_descriptor.file_location] = coreid_index

        return indexes

    @property
    def use_extensions(self) -> bool:
        """`True` if the archive makes use of extensions."""
        return (self.descriptor is not None) and (len(self.descriptor.extensions) > 0)

    @property
    def rows(self) -> List[CoreRow]:
        """A list of :class:`rows.CoreRow` objects representing the content of the archive.

        The list is in order of appearance in the core data file, the same order produced by
        iterating the reader.

        .. warning::

            All rows will be loaded in memory. In case of a large Darwin Core Archive, you may prefer using a for loop.
        """
        return list(self)

    def get_corerow_by_id(self, row_id: str) -> CoreRow:
        """Return the (core) row whose ID is `row_id`.

        :param row_id: ID of the core row you want
        :type row_id: str

        :returns:  :class:`dwca.rows.CoreRow` -- the matching row.
        :raises: :class:`dwca.exceptions.RowNotFound`

        .. warning::

            It is rarely a good idea to rely on the row ID, because:
            1) Not all Darwin Core Archives specifies row IDs.
            2) Nothing guarantees that the ID will actually be unique within the archive (depends
            of the data publisher). In that case, this method don't guarantee which one will be
            returned. :meth:`.get_corerow_by_position` may be more appropriate in this case.

        """
        for row in self:
            if row.id == str(row_id):
                return row

        raise RowNotFound

    def get_corerow_by_position(self, position: int) -> CoreRow:
        """Return a core row according to its position/index in core file.

        :param position: the position (starting at 0) of the row you want in the core file.
        :type position: int

        :returns:  :class:`dwca.rows.CoreRow` -- the matching row.
        :raises: :class:`dwca.exceptions.RowNotFound`

        .. note::

            The position is often an appropriate way to unambiguously identify a core row in
            a DwCA.

        """
        for i, row in enumerate(self):
            if i == position:
                return row

        raise RowNotFound

    def absolute_temporary_path(self, relative_path: str) -> str:
        """Return the absolute path of a file located within the archive.

        This method allows raw access to the files contained in the archive. It can be useful to open additional, \
        non-standard files embedded in the archive, or to open a standard file with another library.

        :param relative_path: the path (relative to the archive root) of the file.
        :type relative_path: str

        :returns: the absolute path to the file.

        Usage::

            dwca.absolute_temporary_path('occurrence.txt')  # => /tmp/afdfsec7/occurrence.txt

        .. warning::
            If the archive is contained in a zip or tgz file, the returned path will point to a temporary file that \
            will be removed when closing the :class:`dwca.read.DwCAReader` instance.

        .. note::
            File existence is not tested.

        """
        return os.path.abspath(
            os.path.join(self._working_directory_path, relative_path)
        )

    def get_descriptor_for(self, relative_path: str) -> DataFileDescriptor:
        """Return a descriptor for the data file located at relative_path.

        :param relative_path: the path (relative to the archive root) to the data file you want info about.
        :type relative_path: str

        :returns:  :class:`dwca.descriptors.DataFileDescriptor`
        :raises: :class:`dwca.exceptions.NotADataFile` if `relative_path` doesn't reference a valid data file.

        Examples::

            dwca.get_descriptor_for('occurrence.txt')
            dwca.get_descriptor_for('verbatim.txt')
        """
        all_datafiles = [self.core_file] + self.extension_files

        for datafile in all_datafiles:
            if datafile.file_descriptor.file_location == relative_path:
                return datafile.file_descriptor

        raise NotADataFile("{fn} is not a data file".format(fn=relative_path))

    def _is_valid_simple_archive(self) -> str:
        # If the working dir appear to contains a valid simple darwin core archive
        # (one single data file + possibly some metadata), returns the name of the data file.
        #
        # Otherwise, throws an InvalidSimpleArchive exception.
        _, _, files = next(os.walk(self._working_directory_path))

        if len(files) == 1:
            return files[0]  # A single file, so that's the one
        elif len(files) == 2:
            # Two files found: if one of them is EML.xml, the other is considered as the data file
            if self.default_metadata_filename in files:
                return [f for f in files if f != self.default_metadata_filename][0]

        raise InvalidSimpleArchive()

    def open_included_file(self, relative_path: str, *args: Any, **kwargs: Any) -> IO:
        """Simple wrapper around Python's build-in `open` function.

        To be used only for reading.

        .. warning ::
            Don't forget to close the files after usage. This is especially important on Windows because temporary
            (extracted) files won't be cleanable if not closed.
        """
        return open(self.absolute_temporary_path(relative_path), *args, **kwargs)

    def _parse_metadata_file(self) -> Optional[Element]:
        """Load the archive (scientific) Metadata file, parse it with\
        ElementTree and return its content (or `None` if the archive has no metadata).

        :raises: :class:`dwca.exceptions.InvalidArchive` if the archive references a non-existent
        metadata file.
        """
        # If the archive has descriptor, look for the metadata filename there.
        if self.descriptor and self.descriptor.metadata_filename:
            filename = self.descriptor.metadata_filename

            try:
                return self._parse_xml_included_file(filename)
            except IOError as exc:
                if exc.errno == ENOENT:  # File not found
                    msg = "{} is referenced in the archive descriptor but missing.".format(
                        filename
                    )
                    raise InvalidArchive(msg)

        else:  # Otherwise, the metadata file has to be named 'EML.xml'
            try:
                return self._parse_xml_included_file(self.default_metadata_filename)
            except IOError as exc:
                if (
                    exc.errno == ENOENT
                ):  # File not found, this is an archive without metadata
                    return None

        assert False  # For MyPy, see: https://github.com/python/mypy/issues/4223#issuecomment-342865133

    def _parse_xml_included_file(self, relative_path: str) -> Element:
        """Load, parse and returns (as ElementTree.Element) XML file located at relative_path."""
        try:
            return ET.parse(self.absolute_temporary_path(relative_path)).getroot()
        except ET.ParseError:
            # In case of parsing error, it might be because of https://github.com/gbif/portal-feedback/issues/4533
            # In that case, we work with a stripped string instead.
            # Note that this method cannot be generalized because it won't work well with encoding specified in the xml
            # tag. This is why we're only choosing it in case of error
            data_as_string = self.open_included_file(relative_path, "r").read()
            return ET.fromstring(data_as_string.strip())

    def _unzip_or_untar(self) -> str:
        """Create a temporary dir. and uncompress/unarchive self.archive_path there.

        Returns the path to that temporary directory.

        Raises InvalidArchive if not a zip nor a tgz file.
        """
        tmp_dir = mkdtemp()

        # We first try to unzip (most common archives)
        try:
            # Security note: with Python < 2.7.4, a zip file may be able to write outside of the
            # directory using absolute paths, parent (..) path, ... See note in ZipFile.extract doc
            zipfile.ZipFile(self.archive_path, "r").extractall(tmp_dir)
        except zipfile.BadZipfile:
            # Doesn't look like a valid zip, let's see if it's a tar archive (possibly compressed)
            try:
                # TODO: Once we only support Python 3.12+, we should pass the filter="data" argument to extractall()
                tarfile.open(self.archive_path, "r:*").extractall(tmp_dir)
            except tarfile.ReadError:
                raise InvalidArchive(
                    "The archive cannot be read. Is it a .zip or .tgz file?"
                )

        return tmp_dir

    def _extract(self) -> Tuple[str, str]:
        """Extract the current (Zip of Tar) archive in a temporary directory and return paths.

        Returns (path_to_clean_afterwards, path_to_content)
        """
        extracted_dir = self._unzip_or_untar()
        content = os.listdir(extracted_dir)
        # If the archive contains a single directory, we assume the real content is indeed under
        # this directory.
        #
        # See https://github.com/BelgianBiodiversityPlatform/python-dwca-reader/issues/49
        if len(content) == 1 and os.path.isdir(os.path.join(extracted_dir, content[0])):
            content_dir = os.path.join(extracted_dir, content[0])
        else:
            content_dir = extracted_dir

        return extracted_dir, content_dir

    def close(self) -> None:
        """Close the Darwin Core Archive and remove temporary/working files.

        .. note::
            - Alternatively, :class:`.DwCAReader` can be instanciated using the `with` statement.\
            (see example above).

        """
        #  Windows can't remove a dir with opened files
        self.core_file.close()
        for extension_file in self.extension_files:
            extension_file.close()
        if self._metafile_handle:
            self._metafile_handle.close()

        if self._directory_to_clean:
            remove_tree(self._directory_to_clean)

    def core_contains_term(self, term_url: str) -> bool:
        """Return `True` if the Core file of the archive contains the `term_url` term."""
        return term_url in self.core_file.file_descriptor.terms

    def __iter__(self) -> Iterator[CoreRow]:
        # A fresh iterator each time, so nesting loops (or calling get_corerow_by_id() from
        # inside one) behaves as expected.
        return self._iter_core_rows()

    def _iter_core_rows(self) -> Iterator[CoreRow]:
        extension_files = self.extension_files
        source_metadata = self.source_metadata

        for row in self.core_file.iter_rows():
            # Set up linked data so the CoreRow will know about them
            row.link_extension_files(extension_files)
            row.link_source_metadata(source_metadata)
            yield row

    def __next__(self):
        return self.next()

    def next(self) -> CoreRow:  # NOQA
        """Return the next core row.

        .. deprecated::
            Iterate over the reader instead. This method keeps its own implicit iterator,
            which is independent of any `for row in reader:` loop: interleaving the two makes
            each of them scan the archive separately. Once this iterator is exhausted it
            raises StopIteration, and the call after that starts a fresh pass from the first
            row rather than raising again.
        """
        if self._default_iterator is None:
            self._default_iterator = self._iter_core_rows()

        try:
            return next(self._default_iterator)
        except StopIteration:
            self._default_iterator = None
            raise
