"""cpe-ops — the operating layer on top of :mod:`cpegen`.

ARCHITECTURE.md §1.8 (additive rule): everything in this package imports
``cpegen`` as it is and never changes it. The frozen ``cpegen`` surface this
package may use is the list in ARCHITECTURE.md §2.2.

Layer: MotherHacker (R&D, open-source). Client dictionaries, aliases and
inventories are HDATA material and never enter this repository.
"""

__version__ = "0.3.0"
