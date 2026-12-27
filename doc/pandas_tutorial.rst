Interaction with Pandas Package
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
.. warning::

    You'll need to `install Pandas <http://pandas.pydata.org/pandas-docs/stable/install.html>`_ first.

`Pandas`_ is a powerful data analysis package that provides the user a large set of functionalities, such as easy
slicing, filtering, calculating and summarizing statistics or plotting.

Python-dwca-reader exposes a :meth:`pd_read` method to easily load the content of a data file (core or extension)
from the archive into a Pandas `DataFrame`_.

The examples below use the archives in
``dwca/test/sample_files``. Run them from that directory.

.. code:: python

   from dwca.read import DwCAReader

   with DwCAReader('gbif-results.zip') as dwca:
      print("Core data file is: {}".format(dwca.descriptor.core.file_location)) # => 'occurrence.txt'

      core_df = dwca.pd_read('occurrence.txt', parse_dates=True)

      # All Pandas functionalities are now available on the core_df DataFrame

.. note::

    :meth:`DwCAReader.pd_read` is a simple wrapper around
    `pandas.read_csv() <https://pandas.pydata.org/pandas-docs/stable/generated/pandas.read_csv.html>`_ and accept the same optional arguments, with a few caveats:
    1) Some of them (`delimiter`, `skiprows`, `encoding`, ...) will be ignored because DwCAReader sets them appropriately for the data file.
    2) Some options of `pandas.read_csv()` make it returns a `TextFileReader` (`chunksize` or `iterator=True` for example). This should be avoided because it is incompatible with the Darwin Core Archives that make use of default values.

.. note::

    Alternatively, you can do `core_df = dwca.pd_read(dwca.core_file_location, ...)` which is handy if you don't know
    the name of the core data file.

As a small example, some applications on the ``core_df``:

.. warning::

    You'll need to `install Seaborn <https://seaborn.pydata.org/installing.html>`_ for this example.

.. code:: python

    import pandas as pd
    import seaborn as sns
    import matplotlib.pyplot as plt

    # Number of records for each institutioncode
    core_df["institutionCode"].value_counts()

    # Select the coordinate information of the first twenty records
    core_df[["decimalLatitude", "decimalLongitude"]].head(20)

    # Count the number of records with date information after 1950
    sum(core_df["year"] > 1950)

    # Require a date and both coordinates. Exclude (0, 0), but keep points
    # on the equator or the prime meridian.
    coords = ["decimalLatitude", "decimalLongitude"]
    dated = core_df.dropna(subset=coords + ["eventDate"])
    valid = dated.loc[~dated[coords].eq(0).all(axis=1)]

    # Count observations by species, including months with no observations.
    count_occ = pd.crosstab(valid["scientificName"], valid["month"])
    count_occ = count_occ.reindex(columns=range(1, 13), fill_value=0)
    fig, ax = plt.subplots(figsize=(9, 1.6))
    sns.heatmap(count_occ, annot=True, fmt="d", cmap="Blues", cbar=False, ax=ax)
    ax.set(xlabel="Month", ylabel="")
    ax.tick_params(axis="y", labelrotation=0)
    fig.tight_layout()
    plt.show()


.. figure:: img/species_counts.png
   :alt: Thirteen observations of Tetraodon fluviatilis. Two in February, three in March, one each in June and August, and three each in November and December.

For more information about `Pandas`_ and `Seaborn`_, see their respective documentation.

.. _Pandas: http://pandas.pydata.org/pandas-docs/stable/
.. _Seaborn: https://seaborn.pydata.org/
.. _DataFrame: https://pandas.pydata.org/pandas-docs/stable/generated/pandas.DataFrame.html

When the DwCA contains multiple files, joining the extensions with the core file could be of interest for further
analysis.

.. code:: python

    import pandas as pd
    from dwca.read import DwCAReader

    with DwCAReader('dwca-2extensions.zip') as dwca:
        # Check the core file of the Archive  (Occurrence, Taxon, ...)
        print("Core type is: {}".format(dwca.descriptor.core.type))

        # Check the available extensions
        print("Available extensions: {}".format([ext.split("/")[-1] for ext in dwca.descriptor.extensions_type]))

        taxon_df = dwca.pd_read('taxon.txt')
        descr_df = dwca.pd_read('description.txt')
        vern_df = dwca.pd_read('vernacularname.txt')

    # Join the information of the description and vernacularname extension to the core taxon information
    # (cfr. database JOIN)
    taxon_df = pd.merge(taxon_df, descr_df, left_on='id', right_on='coreid', how="left")
    taxon_df = pd.merge(taxon_df, vern_df, left_on='id', right_on='coreid', how="left")

The result is the core file joined with the extension files. More information about the Pandas merge is provided in the
`documentation`_.

.. _documentation: http://pandas.pydata.org/pandas-docs/stable/generated/pandas.DataFrame.merge.html

For large files, ``chunksize`` limits the number of rows Pandas reads at a time.
This example uses the archive's ``year``, ``month`` and ``day`` fields to select
Sunday observations without having to parse time zone abbreviations in ``eventDate``.

If the file declares default values in ``meta.xml``, ``pd_read`` cannot apply them
when using ``chunksize`` or ``iterator=True``. For the core file, iterate over
``dwca`` directly as in the last example below.

.. code:: python

    import pandas as pd
    from dwca.read import DwCAReader

    chunksize = 10 # Chosen chunksize to process the data (pick a larger value for real world cases)
    with DwCAReader('gbif-results.zip') as dwca:
        sunday_occ = []
        for chunk in dwca.pd_read('occurrence.txt', chunksize=chunksize):
            dates = pd.to_datetime(chunk[["year", "month", "day"]], errors="coerce")
            sunday_occ.append(chunk.loc[dates.dt.day_of_week == 6])

    sunday_occ = pd.concat(sunday_occ)

More advanced processing is supported by Pandas. However, when only interested in counting the number of occurrences for
a specific condition, Pandas is not always required. As an example, counting the number of occurrences for each species
in the data set is easily supported by the ``Counter`` datatype of Python:

.. code:: python

    from collections import Counter

    from dwca.read import DwCAReader
    from dwca.darwincore.utils import qualname as qn

    with DwCAReader('gbif-results.zip') as dwca:
        count_species = Counter()

        for row in dwca:
            count_species.update([row.data[qn('scientificName')]])

        print(count_species)


Hence, the added value of Pandas depends on the type of analysis. Some more extensive applications of Pandas to work
with Darwin Core data is provided in this `data cleaning`_ tutorial and `data analysis`_ tutorial.

.. _data cleaning: https://github.com/jorisvandenbossche/DS-python-data-analysis/blob/master/_solved/case2_biodiversity_cleaning.ipynb
.. _data analysis: https://github.com/jorisvandenbossche/DS-python-data-analysis/blob/master/_solved/case2_biodiversity_analysis.ipynb