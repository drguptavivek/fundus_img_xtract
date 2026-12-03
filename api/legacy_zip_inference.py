"""Manual legacy ZIP WAI API; see docs/API/remote-inference/legacy-zips.md."""
from flask import jsonify, request, url_for
from flask_login import current_user, login_required

from remote_inference.legacy_zip import service
from . import api_bp


def _error(exc):
    return jsonify(success=False, error=str(exc)), exc.status


@api_bp.get('/remote-inference/legacy-zips/candidates')
@login_required
def legacy_zip_wai_candidates():
    try:
        page=service.list_candidates(current_user.id, service.Filters.parse(request.args))
        data = page.to_dict()
        for row in data['rows']:
            row['verify_url'] = url_for('verify_remedio.verify_edit', encounter_id=row['id'])
            row['review_url'] = url_for('verify_remedio.verify_edit', encounter_id=row['id'], **({'image_id': row['review_image_id']} if row['review_image_id'] else {}))
        return jsonify(success=True, **data)
    except service.LegacyError as exc:
        return _error(exc)


@api_bp.get('/remote-inference/legacy-zips/direct-candidates')
@login_required
def legacy_wai_direct_candidates():
    from remote_inference.legacy_zip.direct_candidates import list_pending
    try:
        data = list_pending(current_user.id, service.Filters.parse(request.args))
        for row in data['rows']:
            row['verify_url'] = url_for('preprocess.anonymize_image', uuid=row['uuid'])
        return jsonify(success=True, **data)
    except service.LegacyError as exc:
        return _error(exc)


@api_bp.patch('/remote-inference/legacy-zips/encounters/<int:encounter_id>/patient-metadata')
@login_required
def legacy_zip_wai_patient_metadata(encounter_id):
    return jsonify(success=False, error='Edit patient details from encounter verification.'), 410


@api_bp.post('/verification/legacy-zips/encounters/<int:encounter_id>/patient-metadata')
@login_required
def legacy_zip_verification_patient_metadata(encounter_id):
    try:
        payload = request.get_json(silent=True)
        if payload is None:
            try:
                payload = {'age': int(request.form.get('age', '')), 'sex': request.form.get('sex')}
            except ValueError:
                raise service.LegacyError('Enter a known age and sex.') from None
        service.save_patient_metadata(current_user.id, encounter_id, service.PatientMetadata.parse(payload))
        if not request.is_json:
            from flask import redirect
            return redirect(url_for('verify_remedio.verify_edit', encounter_id=encounter_id), code=303)
        return jsonify(success=True)
    except service.LegacyError as exc:
        return _error(exc)


@api_bp.post('/remote-inference/legacy-zips/jobs')
@login_required
def legacy_zip_wai_create_job():
    try:
        token=service.create_job(current_user.id, service.ManualSelection.parse(request.get_json(silent=True)), request.remote_addr)
        return jsonify(success=True, token=token, status_url=url_for('fundus_api.legacy_zip_wai_job',token=token)), 202
    except service.LegacyError as exc:
        return _error(exc)


@api_bp.get('/remote-inference/legacy-zips/jobs/<token>')
@login_required
def legacy_zip_wai_job(token):
    try:
        return jsonify(success=True, job=service.get_job(current_user.id, token))
    except service.LegacyError as exc:
        return _error(exc)
