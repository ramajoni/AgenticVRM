"""What a careful model returns for config/policies/sample_lending_programs.pdf - quotes are verbatim from the PDF."""
from vrm.builder.construction import (ApplicantFieldOut, ConditionOut, DocumentOut, EligibilityOut, InfoFieldOut,
                                      IssueOut, OptionOut, PolicyExtraction, ProductOut, Source)


def src(page, quote):
    return Source(page=page, quote=quote)


def info(id, label, type="text", *, quote, page, verify=None, options=(), min=None, max=None, required=True,
         when=None):
    return InfoFieldOut(id=id, label=label, type=type, required=required, pattern=None, min=min, max=max,
                        options=list(options), verify_against=verify, source=src(page, quote),
                        conditions=[ConditionOut(field=f, values=v) for f, v in (when or {}).items()])


def doc(id, name, types, fields, *, quote, page, months=None, expiry=False, when=None):
    conditions = [ConditionOut(field=f, values=v) for f, v in (when or {}).items()]
    return DocumentOut(id=id, name=name, accepted_types=list(types), required_fields=list(fields),
                       months_required=months, check_expiry=expiry, conditions=conditions, source=src(page, quote))


PAN_ALL = dict(page=1, quote="A PAN card is mandatory for every applicant.")


def sample_extraction() -> PolicyExtraction:
    pl = ProductOut(
        id="sample_personal_loan", name="Sample Personal Loan", description="Illustrative personal loan (PL).",
        source=src(2, "4. Sample Personal Loan (PL)"),
        eligibility=EligibilityOut(min_age=21, max_age=60, min_monthly_income=25000, source=src(
            2, "applicants aged 21 to 60 years with a net monthly income of at least Rs 25,000")),
        applicant_fields=[ApplicantFieldOut(
            id="employment_type", question="Are you salaried or self-employed?",
            options=[OptionOut(value="salaried", label="Salaried"), OptionOut(value="self_employed", label="Self-employed")],
            source=src(2, "employment type (salaried or self-employed)"))],
        information=[
            info("full_name", "Full name as on PAN", page=2, quote="full name as on PAN", verify="full_name"),
            info("date_of_birth", "Date of birth", "date", page=2, quote="date of birth", verify="date_of_birth"),
            info("pan_number", "PAN", page=2, quote="date of birth, PAN, email address", verify="pan_number"),
            info("email", "Email", "email", page=2, quote="email address"),
            info("mobile", "Mobile number", "phone", page=2, quote="mobile number"),
            info("employment_type", "Employment type", "choice", page=2, quote="employment type (salaried or self-employed)",
                 options=["salaried", "self_employed"]),
            info("monthly_income", "Net monthly income (Rs)", "number", page=2, verify="net_monthly_income",
                 quote="The net monthly income declared in the application must match the salary slip within 20 percent.",
                 when={"employment_type": ["salaried"]}),
            info("loan_amount", "Loan amount (Rs)", "number", page=2, min=50000, max=1500000,
                 quote="loan amount between Rs 50,000 and Rs 15,00,000"),
            info("tenure_months", "Tenure (months)", "choice", page=2, options=["12", "24", "36", "48"],
                 quote="tenure of 12, 24, 36 or 48 months"),
        ],
        documents=[
            doc("pan", "PAN card", ["pan_card"], ["full_name", "pan_number", "date_of_birth"], **PAN_ALL),
            doc("salary_slip", "Latest salary slip", ["salary_slip"], ["full_name", "employer_name", "net_monthly_income"],
                page=2, quote="the latest salary slip", when={"employment_type": ["salaried"]}),
            doc("bank_statement", "Bank statement, last 3 months", ["bank_statement"], ["full_name"], months=3,
                page=2, quote="bank statements for the last 3 months", when={"employment_type": ["salaried"]}),
            doc("itr", "Income tax return (ITR), latest year", ["itr"], ["full_name"], page=2,
                quote="the income tax return (ITR) for the latest year", when={"employment_type": ["self_employed"]}),
            doc("gst_certificate", "GST registration certificate", ["gst_certificate"], ["business_name", "gst_number"],
                page=2, quote="the GST registration certificate", when={"employment_type": ["self_employed"]}),
        ])
    las = ProductOut(
        id="loan_against_securities", name="Loan Against Securities", description="Loan against demat holdings (LAS).",
        source=src(3, "5. Loan Against Securities (LAS)"),
        eligibility=EligibilityOut(min_age=18, max_age=70, min_monthly_income=None,
                                   source=src(3, "applicants aged 18 to 70 years")),
        applicant_fields=[ApplicantFieldOut(
            id="residential_status", question="Are you a resident Indian or an NRI?",
            options=[OptionOut(value="resident", label="Resident Indian"), OptionOut(value="nri", label="NRI")],
            source=src(3, "status (resident Indian or NRI)"))],
        information=[
            info("full_name", "Full name as on PAN", page=3, quote="full name as on PAN", verify="full_name"),
            info("date_of_birth", "Date of birth", "date", page=3, quote="date of birth", verify="date_of_birth"),
            info("pan_number", "PAN", page=3, quote="date of birth, PAN, email address", verify="pan_number"),
            info("email", "Email", "email", page=3, quote="email address"),
            info("residential_status", "Residential status", "choice", page=3, options=["resident", "nri"],
                 quote="status (resident Indian or NRI)"),
            info("demat_account_number", "Demat account number", page=3, quote="demat account number"),
            info("depository", "Depository", "choice", page=3, options=["NSDL", "CDSL"], quote="depository (NSDL or CDSL)"),
            info("loan_amount", "Loan amount (Rs)", "number", page=3, min=100000, max=20000000,
                 quote="loan amount between Rs 1,00,000 and Rs 2,00,00,000"),
        ],
        documents=[
            doc("pan", "PAN card", ["pan_card"], ["full_name", "pan_number", "date_of_birth"], **PAN_ALL),
            doc("address_proof", "Address proof (Aadhaar, passport, voter ID or driving licence)",
                ["aadhaar", "passport", "voter_id", "driving_licence"], ["full_name", "address"], expiry=True, page=3,
                quote="address proof (Aadhaar, passport, voter ID or driving licence)"),
            doc("demat_statement", "Demat holding statement", [], ["full_name"], page=3,
                quote="a recent demat holding statement"),
            doc("nri_passport", "Passport", ["passport"], ["full_name", "id_number", "expiry_date"], expiry=True, page=3,
                quote="Documents for NRI applicants: passport and overseas address proof",
                when={"residential_status": ["nri"]}),
            doc("overseas_address_proof", "Overseas address proof", [], ["full_name", "address"], page=3,
                quote="Documents for NRI applicants: passport and overseas address proof",
                when={"residential_status": ["nri"]}),
        ])
    bl = ProductOut(
        id="sample_business_loan", name="Sample Business Loan", description="Illustrative business loan (BL).",
        source=src(4, "6. Sample Business Loan (BL)"),
        eligibility=EligibilityOut(min_age=25, max_age=65, min_monthly_income=None,
                                   source=src(4, "applicants aged 25 to 65 years")),
        applicant_fields=[ApplicantFieldOut(
            id="constitution", question="How is your business constituted?",
            options=[OptionOut(value="proprietorship", label="Proprietorship"),
                     OptionOut(value="partnership", label="Partnership"), OptionOut(value="company", label="Company")],
            source=src(4, "constitution (proprietorship, partnership or company)"))],
        information=[
            info("full_name", "Applicant name", page=4, quote="applicant name", verify="full_name"),
            info("pan_number", "PAN", page=4, quote="applicant name, PAN, business name", verify="pan_number"),
            info("business_name", "Business name", page=4, quote="business name", verify="business_name"),
            info("gst_number", "GST number", page=4, quote="GST number", verify="gst_number"),
            info("constitution", "Business constitution", "choice", page=4,
                 options=["proprietorship", "partnership", "company"],
                 quote="constitution (proprietorship, partnership or company)"),
            info("annual_turnover", "Annual turnover (Rs)", "number", page=4, quote="annual turnover"),
            info("loan_amount", "Loan amount (Rs)", "number", page=4, quote="annual turnover, and loan amount"),
        ],
        documents=[
            doc("pan", "PAN card", ["pan_card"], ["full_name", "pan_number"], **PAN_ALL),
            doc("gst_certificate", "GST registration certificate", ["gst_certificate"], ["business_name", "gst_number"],
                page=4, quote="GST registration certificate"),
            doc("itr", "Income tax returns, last 2 years", ["itr"], ["full_name"], page=4,
                quote="income tax returns for the last 2 years"),
            doc("bank_statement", "Bank statement, last 6 months", ["bank_statement"], ["business_name"], months=6,
                page=4, quote="bank statements for the last 6 months"),
            doc("partnership_deed", "Partnership deed", [], [], page=4,
                quote="Documents for partnerships: the partnership deed.", when={"constitution": ["partnership"]}),
            doc("incorporation_certificate", "Certificate of incorporation", [], [], page=4,
                quote="the certificate of incorporation", when={"constitution": ["company"]}),
        ])
    issues = [
        IssueOut(severity="blocking", kind="ambiguous", product_id="loan_against_securities",
                 text="\"A recent demat holding statement\": how recent? Decide the maximum age of the statement.",
                 source=src(3, "a recent demat holding statement")),
        IssueOut(severity="warning", kind="other", product_id="loan_against_securities",
                 text="The cancelled cheque is needed before disbursal, after documentation: left out of scope.",
                 source=src(3, "A cancelled cheque for the repayment account is required before disbursal.")),
        IssueOut(severity="blocking", kind="conflict", product_id="sample_business_loan",
                 text="Minimum age for BL is 25 in section 6.1 but 21 in Annex A. Decide which applies.",
                 source=src(5, "BL | 21 | 65")),
        IssueOut(severity="warning", kind="other", product_id="sample_business_loan",
                 text="Business vintage of at least 3 years cannot be checked from the configured documents.",
                 source=src(4, "whose business has operated for at least 3 years")),
    ]
    return PolicyExtraction(products=[pl, las, bl], issues=issues)
