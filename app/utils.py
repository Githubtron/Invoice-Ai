from passlib.context import CryptContext

pwd_context = CryptContext(schemes=["bcrypt"], deprecated="auto")


def hash_password(password: str) -> str:
    return pwd_context.hash(password)


def verify_password(plain_password: str, password_hash: str) -> bool:
    return pwd_context.verify(plain_password, password_hash)


def format_inr(paise: int | None) -> str:
    """Format integer paise into Indian Rupee string (e.g., 125050 -> '₹1,250.50')."""
    if paise is None:
        return "₹0.00"
    negative = paise < 0
    amount = abs(int(paise))
    rupees = amount // 100
    rem = amount % 100

    # Indian numbering system: last 3 digits, then groups of 2
    s = str(rupees)
    if len(s) > 3:
        last3 = s[-3:]
        rest = s[:-3]
        groups = []
        while len(rest) > 2:
            groups.insert(0, rest[-2:])
            rest = rest[:-2]
        if rest:
            groups.insert(0, rest)
        formatted_rupees = ",".join(groups) + "," + last3
    else:
        formatted_rupees = s

    prefix = "-₹" if negative else "₹"
    return f"{prefix}{formatted_rupees}.{rem:02d}"
