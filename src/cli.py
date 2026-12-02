# src/cli.py
import argparse
import os
import src.config as config # For default paths and settings
from src.countries.registry import available_countries

def parse_arguments():
    """Parses command line arguments for the application."""
    parser = argparse.ArgumentParser(description="IBKR Tax Declaration Engine")

    # Country selection
    parser.add_argument(
        "--country",
        default=getattr(config, "COUNTRY", "de"),
        choices=available_countries(),
        help="Country tax module to use (default: de).",
    )

    # Tax year
    parser.add_argument(
        "--tax-year",
        type=int,
        default=config.TAX_YEAR,
        help=f"Tax year to process (default from src/config.py: {config.TAX_YEAR}).",
    )

    # File paths
    parser.add_argument("--trades", default=config.TRADES_FILE_PATH, help="Path to trades CSV file.")
    parser.add_argument("--cash", default=config.CASH_TRANSACTIONS_FILE_PATH, help="Path to cash transactions CSV file.")
    parser.add_argument("--pos_start", default=config.POSITIONS_START_FILE_PATH, help="Path to start of year positions CSV file.")
    parser.add_argument("--pos_end", default=config.POSITIONS_END_FILE_PATH, help="Path to end of year positions CSV file.")
    parser.add_argument("--corp_actions", default=config.CORPORATE_ACTIONS_FILE_PATH, help="Path to corporate actions CSV file.")
    parser.add_argument(
        "--statement-of-funds", dest="statement_of_funds", metavar="FILE",
        default=getattr(config, "STATEMENT_OF_FUNDS_FILE_PATH", None),
        help="Path to the Statement of Funds CSV (optional; covering every year "
             "up to the tax year). With it the CZ run values currency disposals "
             "(§10 FX gain) and fills in a market's transaction tax when the "
             "Trades file has no Taxes column; without it neither happens.",
    )

    # Operational modes
    parser.add_argument("--interactive", action="store_true", default=None, help="Enable interactive asset classification. Overrides config if set.")
    parser.add_argument("--no-interactive", dest="interactive", action="store_false", help="Disable interactive asset classification. Overrides config if set.")

    # Reporting options
    parser.add_argument("--group-by-type", action="store_true", help="Print detailed events and asset information grouped by asset type/category.")
    parser.add_argument("--count-objects", action="store_true", help="Print counts of different object types after processing.")
    parser.add_argument("--debug-asset-summary", action="store_true", help="Print debug summary of each asset with classification and gross P/L.")
    parser.add_argument("--report-tax-declaration", action="store_true", help="Generate and print a console tax declaration summary. Also generates a PDF report.")
    parser.add_argument("--report-stock-trades-details", type=str, metavar="SYMBOL", help="Generate a detailed report of all trades for a given stock symbol in the tax year.")
    parser.add_argument("--pdf-output-file", type=str, default=None, help="Filename for the PDF report. Defaults to tax_report_<tax_year>.pdf if --report-tax-declaration is used.")

    # Export options (primarily for CZ plugin)
    parser.add_argument("--output-json", type=str, default=None, metavar="FILE", help="Export tax result to JSON file (CZ plugin).")
    parser.add_argument("--output-xlsx", type=str, default=None, metavar="FILE", help="Export tax result to XLSX file (CZ plugin).")
    parser.add_argument("--output-pdf", type=str, default=None, metavar="FILE", help="Export tax result to a PDF report (CZ plugin).")
    parser.add_argument(
        "--cz-fx-mode",
        choices=["daily", "uniform", "compare"],
        default="daily",
        help="CZ FX conversion mode: 'daily' ČNB rates (default), 'uniform' "
             "jednotný kurz per §38/1 ZDP (pokyn GFŘ), or 'compare' to compute "
             "both, print which is cheaper, and export both (suffixed .daily/.uniform).",
    )
    parser.add_argument(
        "--cz-pairing-method",
        choices=["fifo", "lifo", "weighted_average", "optimal", "compare"],
        default="fifo",
        help="CZ §10 lot-matching method for disposed securities: 'fifo' "
             "(default), 'lifo', 'weighted_average' (vážený průměr), 'optimal' "
             "(daňově optimální — globální solver), or 'compare' to score every "
             "method (× FX mode) by final tax and print the cheapest.",
    )

    args = parser.parse_args()

    if args.statement_of_funds and not os.path.isfile(args.statement_of_funds):
        # The pipeline skips a path that does not exist; for a path the user
        # typed, that would silently drop the FX gain and the trade taxes.
        parser.error(f"--statement-of-funds: file not found: {args.statement_of_funds}")

    # Handle the tri-state for args.interactive:
    # If neither --interactive nor --no-interactive is specified, args.interactive will be None.
    # In this case, we should use the value from config.py.
    if args.interactive is None:
        args.interactive = config.IS_INTERACTIVE_CLASSIFICATION # Updated config variable name

    if args.report_tax_declaration and args.pdf_output_file is None:
        args.pdf_output_file = f"tax_report_{args.tax_year}.pdf"

    return args
