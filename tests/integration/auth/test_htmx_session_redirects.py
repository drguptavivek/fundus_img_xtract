"""Expired polling sessions must navigate, not swap the login page into a panel."""
import time

import pytest


@pytest.mark.parametrize('htmx',[True,False])
def test_login_guard_returns_full_navigation_for_expired_poll(client,htmx):
    response=client.get('/uploads/encountersets/wadhwani_inference/jobs/missing/status',headers={'HX-Request':'true'} if htmx else {})
    if htmx:
        assert response.status_code==401
        assert '/login' in response.headers['HX-Redirect']
        assert b'<html' not in response.data.lower()
    else:
        assert response.status_code==302 and '/login' in response.headers['Location']


@pytest.mark.parametrize('htmx',[True,False])
def test_inactivity_timeout_redirects_the_whole_htmx_page(auth_client_factory,admin_user,htmx):
    client=auth_client_factory(admin_user)
    with client.session_transaction() as session:
        session['last_active']=int(time.time())-86400
    response=client.get('/uploads/encountersets/wadhwani_inference/jobs/missing/status',headers={'HX-Request':'true'} if htmx else {})
    if htmx:
        assert response.status_code==401 and '/login' in response.headers['HX-Redirect']
        assert b'<html' not in response.data.lower()
    else:
        assert response.status_code==302 and '/login' in response.headers['Location']
