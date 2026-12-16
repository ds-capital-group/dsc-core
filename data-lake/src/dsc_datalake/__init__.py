"""dsc_datalake: ask for data and get it from storage, fetching only what's missing."""

from dsc_datalake.cache import CacheMissError, FetchFailedError, ReadOnlyLakeError
from dsc_datalake.checks import DataCheckError, Problem
from dsc_datalake.data_lake import DataLake, to_wide
from dsc_datalake.dataset import CacheMode, Dataset, ReadRequest
from dsc_datalake.datasets.accepted_sample import (
    InvalidSampleError,
    NoAcceptedSampleError,
    load_accepted_sample,
)
from dsc_datalake.datasets.adjustment_factors import (
    CONVENTIONS,
    FACTOR_VERSION,
    IncompatibleAdjustmentError,
    UnresolvedAdjustmentError,
    adjust_prices,
    compare_provider_actions,
    event_factors,
    holding_entitlements,
    reference_prices,
)
from dsc_datalake.datasets.corporate_actions import (
    PARSER_VERSION,
    CorporateActionLedger,
    EvidenceRef,
    HolderEvent,
    PortfolioEntitlementTerms,
    PriceAdjustmentTerms,
    ReviewedTerms,
    TaxBasisAllocation,
    build_ledger,
    parse_subject,
)
from dsc_datalake.datasets.equity_coverage import (
    COVERAGE_VERSION,
    ActionCoverageError,
    ActionCoverageWarning,
)
from dsc_datalake.datasets.equity_identity import IDENTITY_VERSION
from dsc_datalake.datasets.equity_prices import MigrationError
from dsc_datalake.datasets.equity_warnings import IncompletePricesWarning
from dsc_datalake.datasets.exchange_calendar import (
    ExpiryAdjustment,
    NextSession,
    SessionUnknownError,
    adjust_expiry,
    as_known_at,
    daily_completeness,
    next_session,
)
from dsc_datalake.datasets.fo_contract_specs import (
    FoContract,
    FoContractCoverage,
    UnresolvedContractTermsError,
    fo_notional,
    fo_premium_value,
    fo_tick_value,
    requires_delivery,
)
from dsc_datalake.datasets.fo_rolls import ROLL_VERSION
from dsc_datalake.datasets.kalshi import kalshi_id
from dsc_datalake.datasets.nse_equity_prices import (
    DEFAULT_EQUITY_SERIES,
    NseEquityCoverage,
    raw_prices_for_adjustment,
)
from dsc_datalake.datasets.nse_fo_contracts import contract_id as fo_contract_id
from dsc_datalake.datasets.nse_fo_contracts import contract_key as fo_contract_key
from dsc_datalake.datasets.nse_fo_contracts import strike_paise
from dsc_datalake.datasets.nse_fo_prices import FO_UNITS, FoPriceCoverage
from dsc_datalake.datasets.nse_price_quality import PriceQualityError
from dsc_datalake.datasets.security_master import (
    AmbiguousIdentityError,
    SecurityIdentity,
    UnknownIdentityError,
    resolve_security,
)
from dsc_datalake.evidence import EquityEvidence, EvidenceError, load_equity_evidence
from dsc_datalake.point_in_time import NotPointInTimeError, PointInTimeLake
from dsc_datalake.registry import RegistryEntry, load_registry
from dsc_datalake.revisions import DataIntegrityError, HistoryUnavailableError
from dsc_datalake.settings import AzureSettings, Settings, StorageConfigError
from dsc_datalake.sources.kalshi import (
    KalshiResponse,
    kalshi_fixture_lake,
    kalshi_lake,
)
from dsc_datalake.sources.source import (
    FetchRequest,
    FetchResult,
    Source,
    SourceError,
    TemporarySourceError,
    UnknownKeyError,
)
from dsc_datalake.storage import (
    LocalStorage,
    Storage,
    copy_storage,
    mirror_storage,
    verify_lake,
)
from dsc_datalake.temporal import SessionEvidenceConflictError, SourceAvailabilityUnknownError
from dsc_datalake.warning_summary import WarningSummary, collect_data_warnings

__version__ = "0.5.0"

__all__ = [
    "WarningSummary",
    "collect_data_warnings",
    "PointInTimeLake",
    "NotPointInTimeError",
    "kalshi_id",
    "KalshiResponse",
    "kalshi_fixture_lake",
    "kalshi_lake",
    "CONVENTIONS",
    "FACTOR_VERSION",
    "PARSER_VERSION",
    "CorporateActionLedger",
    "ReviewedTerms",
    "PriceAdjustmentTerms",
    "HolderEvent",
    "PortfolioEntitlementTerms",
    "TaxBasisAllocation",
    "EvidenceRef",
    "COVERAGE_VERSION",
    "IDENTITY_VERSION",
    "ActionCoverageError",
    "ActionCoverageWarning",
    "IncompletePricesWarning",
    "MigrationError",
    "IncompatibleAdjustmentError",
    "UnresolvedAdjustmentError",
    "adjust_prices",
    "build_ledger",
    "InvalidSampleError",
    "NoAcceptedSampleError",
    "load_accepted_sample",
    "EquityEvidence",
    "EvidenceError",
    "load_equity_evidence",
    "SourceAvailabilityUnknownError",
    "SessionEvidenceConflictError",
    "compare_provider_actions",
    "event_factors",
    "holding_entitlements",
    "parse_subject",
    "reference_prices",
    "FoContract",
    "FoContractCoverage",
    "FO_UNITS",
    "FoPriceCoverage",
    "PriceQualityError",
    "ROLL_VERSION",
    "UnresolvedContractTermsError",
    "fo_contract_id",
    "fo_contract_key",
    "fo_notional",
    "fo_premium_value",
    "fo_tick_value",
    "requires_delivery",
    "strike_paise",
    "DEFAULT_EQUITY_SERIES",
    "NseEquityCoverage",
    "raw_prices_for_adjustment",
    "SecurityIdentity",
    "UnknownIdentityError",
    "AmbiguousIdentityError",
    "resolve_security",
    "as_known_at",
    "adjust_expiry",
    "daily_completeness",
    "ExpiryAdjustment",
    "NextSession",
    "next_session",
    "SessionUnknownError",
    "CacheMissError",
    "CacheMode",
    "DataCheckError",
    "DataLake",
    "DataIntegrityError",
    "HistoryUnavailableError",
    "Dataset",
    "FetchFailedError",
    "ReadOnlyLakeError",
    "FetchRequest",
    "FetchResult",
    "Problem",
    "ReadRequest",
    "RegistryEntry",
    "load_registry",
    "Settings",
    "AzureSettings",
    "StorageConfigError",
    "Storage",
    "LocalStorage",
    "copy_storage",
    "mirror_storage",
    "verify_lake",
    "Source",
    "SourceError",
    "TemporarySourceError",
    "UnknownKeyError",
    "to_wide",
]
