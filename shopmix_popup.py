from playwright.sync_api import TimeoutError


def fechar_noticias(modal):

    if not modal.is_visible():
        return

    try:
        modal.get_by_role(
            "button", name="Close", exact=True
        ).click(timeout=10000)

        modal.wait_for(
            state="hidden", timeout=5000
        )

        return

    except TimeoutError:
        pass

    if not modal.is_visible():
        return

    print("Tentando fechamento alternativo", flush=True)

    modal.evaluate("""
        el => {
            const instancia =
                window.bootstrap?.Modal?.getInstance(el);

            if (instancia) {
                instancia.hide();
            } else if (
                window.jQuery &&
                window.jQuery.fn.modal
            ) {
                window.jQuery(el).modal('hide');
            }
        }
    """)

    modal.wait_for(
        state="hidden", timeout=15000
    )

    print("Janela de noticias fechada", flush=True)
